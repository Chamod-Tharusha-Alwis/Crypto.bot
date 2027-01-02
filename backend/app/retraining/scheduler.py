"""APScheduler setup: 30m UTC Auto Run (:01,:31), hourly UTC loop, daily 00:15 UTC multi-bot
retraining, daily 20:00 Asia/Colombo email, weekly retraining, and live scheduler telemetry."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from pathlib import Path
from typing import Any, Callable

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import Candle, RuntimeHeartbeat
from app.db.session import get_session_factory
from app.observability.daily_report import send_daily_summary_email
from app.observability.logging import record_system_log, redact_text
from app.retraining.service import retrain_and_maybe_promote
from app.runtime.sl_watchdog import SL_WATCHDOG_WORKER_NAME, verify_and_protect_open_positions
from app.runtime.supervisor import (
    AUTO_30M_WORKER_NAME,
    DAILY_RETRAIN_WORKER_NAME,
    HOURLY_WORKER_NAME,
    DemoTradingSupervisor,
    update_heartbeat,
)
from app.safety import MARKET_TYPE_FUTURES, MARKET_TYPE_MT5_DEMO, MARKET_TYPE_SPOT
from app.scanner.service import SCANNER_BOT_SYMBOL

logger = logging.getLogger(__name__)

DEFAULT_RETRAIN_TARGETS: tuple[tuple[str, str, str], ...] = (
    ("BTCUSDT", MARKET_TYPE_FUTURES, "1h"),
    ("BTCUSDT", MARKET_TYPE_SPOT, "1h"),
    ("XAUUSD", MARKET_TYPE_MT5_DEMO, "1h"),
)

_ACTIVE_SCHEDULER: BackgroundScheduler | None = None

_JOB_METADATA: tuple[dict[str, Any], ...] = (
    {
        "id": "sl_protection_watchdog_1m",
        "heartbeat_key": SL_WATCHDOG_WORKER_NAME,
        "label": "Every-Minute Order Sync & SL/TP Watchdog",
        "schedule": "Every 1 minute",
        "trigger": lambda: IntervalTrigger(minutes=1, timezone="UTC"),
    },
    {
        "id": "accounting_reconcile_15m",
        "heartbeat_key": "accounting_reconcile_15m",
        "label": "15m Trade Backfill & $0.05 PnL Reconciliation",
        "schedule": "Every 15 minutes",
        "trigger": lambda: IntervalTrigger(minutes=15, timezone="UTC"),
    },
    {
        "id": "auto_run_30m_cycle",
        "heartbeat_key": AUTO_30M_WORKER_NAME,
        "label": "30m Auto-Run (Data + Safety + AI Scan & Trades)",
        "schedule": "Every 30m at :01 & :31 UTC",
        "trigger": lambda: CronTrigger(minute="1,31", timezone="UTC"),
    },
    {
        "id": "daily_model_retraining",
        "heartbeat_key": DAILY_RETRAIN_WORKER_NAME,
        "label": "Daily Multi-Bot Retraining & Same-Period Eval",
        "schedule": "Daily at 00:15 UTC",
        "trigger": lambda: CronTrigger(hour=0, minute=15, timezone="UTC"),
    },
    {
        "id": "hourly_demo_trading_cycle",
        "heartbeat_key": HOURLY_WORKER_NAME,
        "label": "Hourly 1h Data & Safety Filter Cycle",
        "schedule": "Hourly at :01 UTC",
        "trigger": lambda: CronTrigger(minute=1, timezone="UTC"),
    },
    {
        "id": "daily_summary_email_colombo",
        "heartbeat_key": "daily_summary_email_colombo",
        "label": "Daily Summary Email (Resend)",
        "schedule": "Daily at 20:00 Asia/Colombo",
        "trigger": lambda: CronTrigger(hour=20, minute=0, timezone="Asia/Colombo"),
    },
    {
        "id": "weekly_model_retraining",
        "heartbeat_key": "weekly_model_retraining",
        "label": "Weekly Single-Symbol Retraining",
        "schedule": "Sundays at 01:00 UTC",
        "trigger": lambda: CronTrigger(day_of_week="sun", hour=1, minute=0, timezone="UTC"),
    },
)


def set_active_scheduler(scheduler: BackgroundScheduler | None) -> None:
    global _ACTIVE_SCHEDULER
    _ACTIVE_SCHEDULER = scheduler


def get_scheduler_status(session: Session, now_utc: datetime | None = None) -> list[dict[str, Any]]:
    """Return last run, next run, cycle count, status, and last error for every scheduled job."""
    now = now_utc or datetime.now(timezone.utc)
    heartbeats = {
        hb.worker_name: hb for hb in session.scalars(select(RuntimeHeartbeat)).all()
    }
    sched = _ACTIVE_SCHEDULER
    sched_running = bool(sched is not None and sched.running)

    rows: list[dict[str, Any]] = []
    for meta in _JOB_METADATA:
        jid = meta["id"]
        hb = heartbeats.get(meta["heartbeat_key"]) or heartbeats.get(jid)
        next_run_dt: datetime | None = None
        if sched_running and sched is not None:
            job = sched.get_job(jid)
            if job is not None and job.next_run_time is not None:
                next_run_dt = job.next_run_time.astimezone(timezone.utc)
        if next_run_dt is None:
            try:
                trig = meta["trigger"]()
                nxt = trig.get_next_fire_time(None, now)
                if nxt is not None:
                    next_run_dt = nxt.astimezone(timezone.utc)
            except Exception:
                next_run_dt = None

        rows.append(
            {
                "id": jid,
                "label": meta["label"],
                "schedule": meta["schedule"],
                "scheduler_active": sched_running,
                "status": hb.status if hb else ("scheduled" if sched_running else "idle"),
                "cycle_count": int(hb.cycle_count) if hb else 0,
                "last_run_at": hb.last_heartbeat_at.isoformat() if hb else None,
                "next_run_at": next_run_dt.isoformat() if next_run_dt else None,
                "last_decision": hb.last_decision if hb else None,
                "last_error": hb.last_error if hb else None,
            }
        )
    return rows


def train_and_evaluate_all_bots(
    session: Session,
    artifacts_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Train & evaluate ALL 5 bots honestly:
    1. ALL_MARKET_AI (usdtm_futures, 30m preferred, 1h fallback)
    2. BTCUSDT (usdtm_futures, 1h)
    3. BTCUSDT (spot, 1h)
    4. SCANNER_TOP30 (usdtm_futures, 1h)
    5. XAUUSD (mt5_demo, 1h)

    If candle data is missing/insufficient for a bot, explicitly reports 'missing_data' — NEVER fakes a model.
    """
    from app.scanner.all_coin import (
        ALL_MARKET_AI_SYMBOL,
        ALL_MARKET_AI_TIMEFRAME,
        train_universal_cross_coin_model,
    )

    results: list[dict[str, Any]] = []

    # 1. ALL_MARKET_AI (STRICTLY 30m closed candles to match live 30m auto-run; never silently fall back to 1h!)
    ai_tf = ALL_MARKET_AI_TIMEFRAME
    cnt_30m_coins = int(
        session.scalar(
            select(func.count())
            .select_from(
                select(Candle.symbol)
                .where(Candle.market_type == MARKET_TYPE_FUTURES, Candle.timeframe == ai_tf)
                .group_by(Candle.symbol)
                .having(func.count(Candle.open_time) >= 200)
                .subquery()
            )
        )
        or 0
    )
    if cnt_30m_coins < 1:
        results.append(
            {
                "bot": f"{ALL_MARKET_AI_SYMBOL}/{MARKET_TYPE_FUTURES}",
                "timeframe": ai_tf,
                "status": "missing_data",
                "reason": (
                    f"Missing closed {ai_tf} candles for {ALL_MARKET_AI_SYMBOL}/{MARKET_TYPE_FUTURES}: "
                    f"need >= 200 closed {ai_tf} bars (refusing 1h mismatch against 30m auto-run)."
                ),
            }
        )
    else:
        try:
            mv = train_universal_cross_coin_model(
                session=session,
                timeframe=ai_tf,
                artifacts_dir=artifacts_dir,
                target_symbol=ALL_MARKET_AI_SYMBOL,
            )
            results.append(
                {
                    "bot": f"{ALL_MARKET_AI_SYMBOL}/{MARKET_TYPE_FUTURES}",
                    "timeframe": ai_tf,
                    "status": mv.status,
                    "version_tag": mv.version_tag,
                    "approved_for_auto": mv.approved_for_auto,
                    "decision_reason": mv.decision_reason,
                    "same_period_comparison": (mv.baseline_comparison_json or {}).get("same_period_comparison"),
                }
            )
        except ValueError as exc:
            results.append(
                {
                    "bot": f"{ALL_MARKET_AI_SYMBOL}/{MARKET_TYPE_FUTURES}",
                    "timeframe": ai_tf,
                    "status": "missing_data",
                    "reason": str(exc),
                }
            )
        except Exception as exc:
            results.append(
                {
                    "bot": f"{ALL_MARKET_AI_SYMBOL}/{MARKET_TYPE_FUTURES}",
                    "timeframe": ai_tf,
                    "status": "error",
                    "reason": redact_text(str(exc)),
                }
            )

    # 2. SCANNER_TOP30 (usdtm_futures, 1h universal multi-coin model)
    try:
        mv_sc = train_universal_cross_coin_model(
            session=session,
            timeframe="1h",
            artifacts_dir=artifacts_dir,
            target_symbol=SCANNER_BOT_SYMBOL,
        )
        results.append(
            {
                "bot": f"{SCANNER_BOT_SYMBOL}/{MARKET_TYPE_FUTURES}",
                "timeframe": "1h",
                "status": mv_sc.status,
                "version_tag": mv_sc.version_tag,
                "approved_for_auto": mv_sc.approved_for_auto,
                "decision_reason": mv_sc.decision_reason,
                "same_period_comparison": (mv_sc.baseline_comparison_json or {}).get("same_period_comparison"),
            }
        )
    except ValueError as exc:
        results.append(
            {
                "bot": f"{SCANNER_BOT_SYMBOL}/{MARKET_TYPE_FUTURES}",
                "timeframe": "1h",
                "status": "missing_data",
                "reason": str(exc),
            }
        )
    except Exception as exc:
        results.append(
            {
                "bot": f"{SCANNER_BOT_SYMBOL}/{MARKET_TYPE_FUTURES}",
                "timeframe": "1h",
                "status": "error",
                "reason": redact_text(str(exc)),
            }
        )

    # 3, 4, 5. Single-symbol bots: BTCUSDT futures, BTCUSDT spot, XAUUSD mt5_demo
    for sym, mt, tf in DEFAULT_RETRAIN_TARGETS:
        have_bars = int(
            session.scalar(
                select(func.count(Candle.open_time)).where(
                    Candle.symbol == sym,
                    Candle.market_type == mt,
                    Candle.timeframe == tf,
                )
            )
            or 0
        )
        if have_bars < 260:
            results.append(
                {
                    "bot": f"{sym}/{mt}",
                    "timeframe": tf,
                    "status": "missing_data",
                    "candles_available": have_bars,
                    "candles_required": 260,
                    "reason": (
                        f"Missing closed {tf} candles for {sym}/{mt}: have {have_bars}, need >= 260. "
                        + ("Connect MT5 Demo EA to upload XAUUSD history." if mt == MARKET_TYPE_MT5_DEMO else "Run Backfill Data first.")
                    ),
                }
            )
            continue
        try:
            mv_s = retrain_and_maybe_promote(
                session=session,
                symbol=sym,
                market_type=mt,
                timeframe=tf,
                artifacts_root=artifacts_dir,
            )
            results.append(
                {
                    "bot": f"{sym}/{mt}",
                    "timeframe": tf,
                    "status": mv_s.status,
                    "version_tag": mv_s.version_tag,
                    "approved_for_auto": mv_s.approved_for_auto,
                    "decision_reason": mv_s.decision_reason,
                }
            )
        except Exception as exc:
            results.append(
                {
                    "bot": f"{sym}/{mt}",
                    "timeframe": tf,
                    "status": "error",
                    "reason": redact_text(str(exc)),
                }
            )

    summary_txt = "; ".join(f"{r['bot']}={r['status']}" for r in results)
    record_system_log(session, "INFO", "retraining", f"Multi-bot training cycle: {summary_txt}")
    return results


def run_weekly_retraining_cycle(
    targets: tuple[tuple[str, str, str], ...] = DEFAULT_RETRAIN_TARGETS,
) -> list[dict[str, object]]:
    """Run retraining & unseen-data promotion checks for each separated (symbol, market_type)."""
    results: list[dict[str, object]] = []
    session_factory = get_session_factory()
    errors: list[str] = []
    for symbol, market_type, timeframe in targets:
        with session_factory() as session:
            try:
                mv = retrain_and_maybe_promote(
                    session=session,
                    symbol=symbol,
                    market_type=market_type,
                    timeframe=timeframe,
                )
                results.append(
                    {
                        "symbol": symbol,
                        "market_type": market_type,
                        "version_tag": mv.version_tag,
                        "status": mv.status,
                        "decision_reason": mv.decision_reason,
                    }
                )
            except Exception as exc:
                logger.warning(
                    "Weekly retraining skipped/failed for %s/%s: %s", symbol, market_type, exc
                )
                errors.append(f"{symbol}/{market_type}: {redact_text(str(exc))}")
                results.append(
                    {
                        "symbol": symbol,
                        "market_type": market_type,
                        "status": "error",
                        "error": str(exc),
                    }
                )
    with session_factory() as session:
        update_heartbeat(
            session,
            "weekly_model_retraining",
            status="degraded" if errors else "running",
            last_error="; ".join(errors) if errors else None,
        )
        if errors:
            from app.observability.alerts import dispatch_alert

            dispatch_alert(
                session,
                "WARNING",
                "scheduler_job_failed",
                f"Weekly retraining had errors: {'; '.join(errors)[:300]}",
            )
    return results


def run_daily_summary_job() -> dict[str, object]:
    """Scheduled daily 20:00 Asia/Colombo summary email job (always runs even with 0 trades)."""
    with get_session_factory()() as session:
        try:
            res = send_daily_summary_email(session)
            update_heartbeat(session, "daily_summary_email_colombo", status="running", last_error=None)
            return res
        except Exception as exc:
            err = redact_text(str(exc))
            update_heartbeat(session, "daily_summary_email_colombo", status="degraded", last_error=err)
            from app.observability.alerts import dispatch_alert

            dispatch_alert(session, "CRITICAL", "scheduler_job_failed", f"Daily summary email job failed: {err}")
            raise


def run_hourly_demo_trading_job() -> dict[str, object]:
    """Scheduled hourly UTC job (at minute 1 after 1h candles close)."""
    with get_session_factory()() as session:
        try:
            return DemoTradingSupervisor().run_hourly_cycle(session=session)
        except Exception as exc:
            err = redact_text(str(exc))
            update_heartbeat(session, HOURLY_WORKER_NAME, status="degraded", last_error=err)
            from app.observability.alerts import dispatch_alert

            dispatch_alert(session, "CRITICAL", "scheduler_job_failed", f"Hourly demo trading job failed: {err}")
            raise


def run_30m_auto_trading_job() -> dict[str, object]:
    """Scheduled 30-minute UTC job (at :01 and :31 UTC after 30m candles close):
    auto-collect & fill missing 30m candles, auto-close SL/TP/time-limit exits,
    run Market Safety Filter, and execute running demo bots without button clicks."""
    with get_session_factory()() as session:
        try:
            return DemoTradingSupervisor().run_30m_auto_cycle(session=session)
        except Exception as exc:
            err = redact_text(str(exc))
            update_heartbeat(session, AUTO_30M_WORKER_NAME, status="degraded", last_error=err)
            from app.observability.alerts import dispatch_alert

            dispatch_alert(session, "CRITICAL", "scheduler_job_failed", f"30m auto-run job failed: {err}")
            raise


def run_daily_retraining_job() -> dict[str, object]:
    """Daily 00:15 UTC multi-bot retraining; keeps a new model ONLY if better on same unseen period."""
    with get_session_factory()() as session:
        try:
            results = train_and_evaluate_all_bots(session=session)
            errs = [f"{r['bot']}: {r.get('reason')}" for r in results if r.get("status") == "error"]
            update_heartbeat(
                session,
                DAILY_RETRAIN_WORKER_NAME,
                status="degraded" if errs else "running",
                last_decision=f"{sum(1 for r in results if r.get('status') == 'active')} active",
                last_error="; ".join(errs) if errs else None,
            )
            if errs:
                from app.observability.alerts import dispatch_alert

                dispatch_alert(
                    session,
                    "WARNING",
                    "scheduler_job_failed",
                    f"Daily retraining reported errors: {'; '.join(errs)[:300]}",
                )
            return {"status": "ok", "results": results}
        except Exception as exc:
            err = redact_text(str(exc))
            logger.warning("Daily multi-bot retraining failed: %s", err)
            update_heartbeat(session, DAILY_RETRAIN_WORKER_NAME, status="degraded", last_error=err)
            from app.observability.alerts import dispatch_alert

            dispatch_alert(session, "CRITICAL", "scheduler_job_failed", f"Daily retraining job crashed: {err}")
            return {"status": "error", "error": err}


def run_sl_watchdog_1m_job() -> dict[str, object]:
    """Every-minute Order Sync + SL/TP Watchdog:
    1. Bidirectionally reconciles open DB trades vs Binance Demo (catches Algo TP/SL closes like
       1000CHEEMSUSDT immediately, syncs partial fills, cancels leftover Algo/standard orders).
    2. Verifies every open demo position has live exchange SL/TP (restores once or fail-closes)."""
    with get_session_factory()() as session:
        try:
            # 1. Bidirectional position & leftover-order reconciliation every 1 minute!
            reconcile_summary: dict[str, Any] = {}
            try:
                rec_rep = DemoTradingSupervisor().startup_reconcile(
                    session=session, market_type=MARKET_TYPE_FUTURES
                )
                reconcile_summary = {
                    "closed_in_db": rec_rep.closed_in_db,
                    "imported_from_exchange": rec_rep.imported_from_exchange,
                    "partial_fills_synced": rec_rep.partial_fills_synced,
                    "cancelled_orphan_orders": rec_rep.cancelled_orphan_orders,
                }
            except Exception as rec_exc:
                rec_err = redact_text(str(rec_exc))
                record_system_log(session, "ERROR", "reconciler", f"1m reconcile error: {rec_err}")

            # 2. Verify SL/TP protection on every open position
            res = verify_and_protect_open_positions(session=session)
            res["reconcile"] = reconcile_summary
            unprot = res.get("unprotected_positions") or []
            err_msg = "; ".join(f"{u['symbol']}: {u['reason']}" for u in unprot) if unprot else None
            update_heartbeat(
                session,
                SL_WATCHDOG_WORKER_NAME,
                status="failed" if unprot else "running",
                last_decision="UNPROTECTED" if unprot else f"OK ({res.get('open_positions', 0)} open)",
                last_error=err_msg,
            )
            return res
        except Exception as exc:
            err = redact_text(str(exc))
            update_heartbeat(session, SL_WATCHDOG_WORKER_NAME, status="degraded", last_error=err)
            from app.observability.alerts import dispatch_alert

            dispatch_alert(session, "CRITICAL", "scheduler_job_failed", f"SL watchdog / 1m sync job failed: {err}")
            return {"checked": False, "error": err}


def run_accounting_reconcile_15m_job() -> dict[str, object]:
    """Every-15m accounting backfill + strict $0.05 DB-vs-Binance income reconciliation."""
    with get_session_factory()() as session:
        try:
            from app.runtime.accounting import (
                backfill_all_pending_closed_trades,
                reconcile_db_vs_binance_income,
            )

            bf = backfill_all_pending_closed_trades(session)
            rec = reconcile_db_vs_binance_income(session, alert_on_mismatch=True)
            mismatch = bool(rec.get("exchange_income_available") and not rec.get("reconciled"))
            err_msg = (
                f"PnL diff=${rec.get('net_pnl_diff_usdt', 0):+.4f} (pending={rec.get('db_pending_count', 0)})"
                if mismatch
                else None
            )
            update_heartbeat(
                session,
                "accounting_reconcile_15m",
                status="degraded" if mismatch else "running",
                last_decision="MISMATCH" if mismatch else "RECONCILED",
                last_error=err_msg,
            )
            return {"backfill": bf, "reconciliation": rec}
        except Exception as exc:
            err = redact_text(str(exc))
            update_heartbeat(session, "accounting_reconcile_15m", status="degraded", last_error=err)
            from app.observability.alerts import dispatch_alert

            dispatch_alert(session, "CRITICAL", "scheduler_job_failed", f"15m accounting reconcile failed: {err}")
            return {"status": "error", "error": err}


def create_weekly_scheduler(
    job_func: Callable[[], object] = run_weekly_retraining_cycle,
    daily_email_func: Callable[[], object] = run_daily_summary_job,
    hourly_trading_func: Callable[[], object] = run_hourly_demo_trading_job,
    auto_30m_func: Callable[[], object] = run_30m_auto_trading_job,
    daily_retrain_func: Callable[[], object] = run_daily_retraining_job,
    sl_watchdog_func: Callable[[], object] = run_sl_watchdog_1m_job,
    accounting_15m_func: Callable[[], object] = run_accounting_reconcile_15m_job,
) -> BackgroundScheduler:
    """Create BackgroundScheduler with:
    0. Every-minute Stop-Loss Protection Watchdog
    1. 30-minute UTC Auto Run (:01 and :31 UTC after 30m candle close)
    2. Hourly UTC trading/collection/safety scan at minute 1
    3. Daily 00:15 UTC multi-bot model retraining (replace only if better on same unseen period)
    4. Daily 20:00 Asia/Colombo summary email via Resend
    5. Weekly Sunday 01:00 UTC single-symbol model retraining
    """
    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(
        sl_watchdog_func,
        trigger=IntervalTrigger(minutes=1, timezone="UTC"),
        id="sl_protection_watchdog_1m",
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        accounting_15m_func,
        trigger=IntervalTrigger(minutes=15, timezone="UTC"),
        id="accounting_reconcile_15m",
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        auto_30m_func,
        trigger=CronTrigger(minute="1,31", timezone="UTC"),
        id="auto_run_30m_cycle",
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        hourly_trading_func,
        trigger=CronTrigger(minute=1, timezone="UTC"),
        id="hourly_demo_trading_cycle",
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        daily_retrain_func,
        trigger=CronTrigger(hour=0, minute=15, timezone="UTC"),
        id="daily_model_retraining",
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        job_func,
        trigger=CronTrigger(day_of_week="sun", hour=1, minute=0, timezone="UTC"),
        id="weekly_model_retraining",
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        daily_email_func,
        trigger=CronTrigger(hour=20, minute=0, timezone="Asia/Colombo"),
        id="daily_summary_email_colombo",
        replace_existing=True,
        max_instances=1,
    )
    return scheduler
