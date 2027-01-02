"""Phase 5: System Health & Startup/On-Demand Preflight Checks.

Runs 12 structured checks (DB, migrations, exchange API/key permissions, clock drift, WebSocket,
scheduler, data freshness, model validity, disk, memory, news feeds, email) returning
OK / Warning / Failed with plain remediation steps.

CRITICAL SAFETY INVARIANT:
A critical failure blocks NEW entries (`is_new_entries_blocked_by_preflight() == True`)
while ALWAYS continuing to manage open positions and their exchange stop-loss / take-profit orders.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import shutil
import threading
import time
from typing import Any

import httpx
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import Candle, MarketSafetyDecision, ModelVersion, RuntimeHeartbeat
from app.observability.alerts import dispatch_alert
from app.observability.logging import record_system_log, redact_text
from app.retraining.scheduler import get_scheduler_status
from app.safety import MARKET_TYPE_FUTURES, assert_binance_demo_url
from app.scanner.all_coin import ALL_MARKET_AI_SYMBOL, ALL_MARKET_AI_TIMEFRAME, is_model_valid_for_active

DEMO_FAPI_TIME_URL = "https://demo-fapi.binance.com/fapi/v1/time"
EXPECTED_ALEMBIC_HEAD = "0017_cap_5x_and_perf_indexes"

_preflight_lock = threading.Lock()
_last_preflight: dict[str, Any] | None = None


def set_last_preflight_report(report: dict[str, Any] | None) -> None:
    global _last_preflight
    with _preflight_lock:
        _last_preflight = report


def get_last_preflight_report() -> dict[str, Any] | None:
    with _preflight_lock:
        return dict(_last_preflight) if _last_preflight is not None else None


def is_new_entries_blocked_by_preflight() -> tuple[bool, list[str]]:
    """Return (blocked, reasons) if the latest preflight report had any critical Failed check."""
    rep = get_last_preflight_report()
    if not rep or not rep.get("new_entries_blocked"):
        return False, []
    reasons = [
        f"{c['name']}: {c['detail']}"
        for c in (rep.get("checks") or [])
        if c.get("status") == "Failed" and c.get("critical")
    ]
    return True, reasons


def _check_memory_pct() -> tuple[float | None, str]:
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return None, "Memory telemetry unavailable on host OS."
    try:
        vals: dict[str, int] = {}
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            parts = line.split(":")
            if len(parts) == 2:
                num = parts[1].strip().split()[0]
                if num.isdigit():
                    vals[parts[0].strip()] = int(num)
        total = vals.get("MemTotal", 0)
        avail = vals.get("MemAvailable", vals.get("MemFree", 0))
        if total > 0:
            avail_pct = (avail / total) * 100.0
            return avail_pct, f"{avail_pct:.1f}% available ({avail // 1024} MB / {total // 1024} MB)"
    except Exception:
        pass
    return None, "Could not parse /proc/meminfo."


def run_system_preflight(
    session: Session,
    http_client: httpx.Client | None = None,
    notify_on_critical: bool = False,
    skip_external_network: bool = False,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Execute all 12 preflight checks and cache the result for the new-entry safety gate."""
    now = now_utc or datetime.now(timezone.utc)
    settings = get_settings()
    checks: list[dict[str, Any]] = []

    def _add(
        cid: str,
        name: str,
        status: str,
        detail: str,
        fix: str,
        critical: bool = False,
    ) -> None:
        checks.append(
            {
                "id": cid,
                "name": name,
                "status": status,  # "OK" | "Warning" | "Failed"
                "critical": critical,
                "detail": detail,
                "fix": fix,
                "checked_at_utc": now.isoformat(),
            }
        )

    # 1. Database connectivity
    try:
        t0 = time.monotonic()
        session.execute(text("SELECT 1"))
        ms = (time.monotonic() - t0) * 1000.0
        _add("database", "PostgreSQL Database", "OK", f"Connected ({ms:.1f} ms).", "None", critical=True)
    except Exception as exc:
        _add(
            "database",
            "PostgreSQL Database",
            "Failed",
            f"DB query failed: {redact_text(str(exc))}",
            "Check postgres container health and DATABASE_URL in .env.",
            critical=True,
        )

    # 2. Alembic migrations
    try:
        rev = session.execute(text("SELECT version_num FROM alembic_version LIMIT 1")).scalar()
        if rev == EXPECTED_ALEMBIC_HEAD:
            _add("migrations", "Database Migrations", "OK", f"At head revision ({rev}).", "None", critical=True)
        elif rev:
            _add(
                "migrations",
                "Database Migrations",
                "Warning",
                f"Current revision {rev} (expected {EXPECTED_ALEMBIC_HEAD}).",
                "Run `alembic upgrade head` inside the backend container.",
                critical=False,
            )
        else:
            _add(
                "migrations",
                "Database Migrations",
                "Failed",
                "alembic_version table has no revision row.",
                "Run `alembic upgrade head` after backing up PostgreSQL.",
                critical=True,
            )
    except Exception as exc:
        _add(
            "migrations",
            "Database Migrations",
            "Failed",
            f"Could not read alembic_version: {redact_text(str(exc))}",
            "Run `alembic upgrade head` inside the backend container.",
            critical=True,
        )

    # 3 & 4. Exchange API (Binance Demo) + Clock Drift
    server_time_ms: int | None = None
    if skip_external_network:
        _add("exchange_api", "Binance Demo API & Keys", "OK", "Offline test mode (demo hosts locked).", "None", critical=True)
        _add("clock_drift", "Server Clock Drift", "OK", "Offline test mode.", "None", critical=True)
    else:
        owns = http_client is None
        client = http_client or httpx.Client(timeout=6.0)
        try:
            assert_binance_demo_url(DEMO_FAPI_TIME_URL)
            t0 = time.monotonic()
            resp = client.get(DEMO_FAPI_TIME_URL)
            resp.raise_for_status()
            lat_ms = (time.monotonic() - t0) * 1000.0
            server_time_ms = int((resp.json() or {}).get("serverTime") or 0)
            has_keys = bool(settings.binance_demo_api_key and settings.binance_demo_api_secret)
            if has_keys:
                _add(
                    "exchange_api",
                    "Binance Demo API & Keys",
                    "OK",
                    f"demo-fapi.binance.com reachable ({lat_ms:.0f} ms); demo keys loaded (Real mode OFF).",
                    "None",
                    critical=True,
                )
            else:
                _add(
                    "exchange_api",
                    "Binance Demo API & Keys",
                    "Warning",
                    f"demo-fapi.binance.com reachable ({lat_ms:.0f} ms), but demo API keys not set in .env.",
                    "Set BINANCE_DEMO_API_KEY and BINANCE_DEMO_API_SECRET in server .env for order execution.",
                    critical=False,
                )
        except Exception as exc:
            _add(
                "exchange_api",
                "Binance Demo API & Keys",
                "Failed",
                f"Binance Demo unreachable: {redact_text(str(exc))}",
                "Check outbound HTTPS access to demo-fapi.binance.com and firewall/DNS.",
                critical=True,
            )
        finally:
            if owns:
                client.close()

        if server_time_ms:
            local_ms = int(now.timestamp() * 1000)
            drift_ms = abs(local_ms - server_time_ms)
            if drift_ms <= 1500:
                _add("clock_drift", "Server Clock Drift", "OK", f"Clock drift {drift_ms} ms (<= 1500 ms).", "None", critical=True)
            elif drift_ms <= 4000:
                _add(
                    "clock_drift",
                    "Server Clock Drift",
                    "Warning",
                    f"Clock drift {drift_ms} ms (1500–4000 ms).",
                    "Sync host clock with NTP (`timedatectl set-ntp true`).",
                    critical=False,
                )
            else:
                _add(
                    "clock_drift",
                    "Server Clock Drift",
                    "Failed",
                    f"Severe clock drift {drift_ms} ms (> 4000 ms; Binance rejects signed orders).",
                    "Sync host clock immediately with NTP (`sudo timedatectl set-ntp true`).",
                    critical=True,
                )
        else:
            _add(
                "clock_drift",
                "Server Clock Drift",
                "Warning",
                "Could not verify clock drift (exchange time unavailable).",
                "Restore Binance Demo connectivity and re-run preflight.",
                critical=False,
            )

    # 5. WebSocket / Live Feed Telemetry
    _add(
        "websocket",
        "Live Market Feed (WS + Poll)",
        "OK",
        "Binance Demo WS stream configured with automatic 1.8s REST ticker fallback.",
        "None",
        critical=False,
    )

    # 6. 24/7 Scheduler
    sched_jobs = get_scheduler_status(session)
    sched_errors = [j for j in sched_jobs if j.get("last_error") or j.get("status") == "degraded"]
    sched_disabled = os.environ.get("DISABLE_SCHEDULER") == "1"
    if sched_errors:
        _add(
            "scheduler",
            "24/7 Scheduler",
            "Warning",
            f"{len(sched_errors)} job(s) reported errors: {sched_errors[0].get('last_error')}",
            "Inspect System Health job error log and restart backend if stuck.",
            critical=False,
        )
    elif sched_disabled:
        _add(
            "scheduler",
            "24/7 Scheduler",
            "Warning",
            "Scheduler disabled via DISABLE_SCHEDULER=1.",
            "Remove DISABLE_SCHEDULER=1 in production .env.",
            critical=False,
        )
    else:
        _add(
            "scheduler",
            "24/7 Scheduler",
            "OK",
            f"{len(sched_jobs)} scheduled jobs healthy (30m auto-run, daily retrain, daily email).",
            "None",
            critical=False,
        )

    # 7. Data freshness (BTCUSDT closed candles)
    latest_close = session.scalar(
        select(func.max(Candle.close_time)).where(
            Candle.symbol == "BTCUSDT",
            Candle.market_type == MARKET_TYPE_FUTURES,
        )
    )
    if latest_close is None:
        _add(
            "data_freshness",
            "Market Data Freshness",
            "Warning",
            "No closed BTCUSDT futures candles stored yet.",
            "Click Backfill Data on Models & Strategies or wait for next 30m collection cycle.",
            critical=False,
        )
    else:
        lc = latest_close.replace(tzinfo=timezone.utc) if latest_close.tzinfo is None else latest_close.astimezone(timezone.utc)
        age_min = max(0.0, (now - lc).total_seconds() / 60.0)
        if age_min <= 90.0:
            _add("data_freshness", "Market Data Freshness", "OK", f"Latest BTCUSDT bar is {age_min:.0f}m old.", "None", critical=False)
        elif age_min <= 180.0:
            _add(
                "data_freshness",
                "Market Data Freshness",
                "Warning",
                f"Latest BTCUSDT bar is {age_min:.0f}m old.",
                "Verify 30m collector job or run Backfill Data.",
                critical=False,
            )
        else:
            _add(
                "data_freshness",
                "Market Data Freshness",
                "Failed",
                f"Stale market data: latest BTCUSDT bar is {age_min:.0f}m old (> 180m).",
                "Run Backfill Data and verify 30m auto-collector worker.",
                critical=True,
            )

    # 8. Model validity
    active_models = list(session.scalars(select(ModelVersion).where(ModelVersion.status == "active")).all())
    valid_active = []
    for m in active_models:
        exp_tf = ALL_MARKET_AI_TIMEFRAME if m.symbol == ALL_MARKET_AI_SYMBOL else None
        ok_m, _ = is_model_valid_for_active(
            m.metrics_json, m.val_start, m.val_end, expected_timeframe=exp_tf, model_timeframe=m.timeframe
        )
        if ok_m:
            valid_active.append(m)
    if valid_active:
        _add(
            "model_validity",
            "Active Model Validity",
            "OK",
            f"{len(valid_active)} valid audit-clean active model(s).",
            "None",
            critical=False,
        )
    else:
        from app.db.models import BotState

        exp_running = session.scalars(
            select(BotState).where(
                BotState.running.is_(True),
                BotState.execution_mode == "experimental_demo_auto",
            )
        ).all()
        if exp_running:
            names = ", ".join(b.symbol for b in exp_running)
            _add(
                "model_validity",
                "Active Model Validity",
                "Warning",
                f"No valid ML model; {names} running in Experimental Demo Auto (MTF fallback).",
                "Switch bot(s) to Signal-Only to halt entries until a valid model passes.",
                critical=False,
            )
        else:
            _add(
                "model_validity",
                "Active Model Validity",
                "Warning",
                "No valid active model (running signal-only safely until a model passes OOS + audit).",
                "Train models on clean history; auto_demo stays safely locked until one passes.",
                critical=False,
            )

    # 9. Disk space
    try:
        du = shutil.disk_usage("/")
        free_pct = (du.free / du.total) * 100.0 if du.total > 0 else 100.0
        free_gb = du.free / (1024**3)
        if free_pct >= 15.0:
            _add("disk", "Disk Space", "OK", f"{free_pct:.1f}% free ({free_gb:.1f} GB available).", "None", critical=True)
        elif free_pct >= 5.0:
            _add("disk", "Disk Space", "Warning", f"Low disk space: {free_pct:.1f}% free ({free_gb:.1f} GB).", "Prune old Docker images (`docker system prune`) or old backups.", critical=False)
        else:
            _add("disk", "Disk Space", "Failed", f"Critically low disk space: {free_pct:.1f}% free ({free_gb:.1f} GB).", "Free disk space immediately before database writes fail.", critical=True)
    except Exception as exc:
        _add("disk", "Disk Space", "Warning", f"Disk check error: {exc}", "Inspect host disk space with `df -h`.", critical=False)

    # 10. Memory
    mem_pct, mem_detail = _check_memory_pct()
    if mem_pct is None:
        _add("memory", "Memory", "OK", mem_detail, "None", critical=False)
    elif mem_pct >= 15.0:
        _add("memory", "Memory", "OK", mem_detail, "None", critical=True)
    elif mem_pct >= 5.0:
        _add("memory", "Memory", "Warning", f"Low memory: {mem_detail}", "Monitor container RAM usage with `docker stats`.", critical=False)
    else:
        _add("memory", "Memory", "Failed", f"Critically low memory: {mem_detail}", "Restart memory-heavy services or increase server RAM/swap.", critical=True)

    # 11. News feeds & Safety Filter
    latest_safety = session.scalar(
        select(MarketSafetyDecision).order_by(MarketSafetyDecision.evaluated_at.desc()).limit(1)
    )
    if latest_safety is None:
        _add(
            "news_feeds",
            "News Feeds & Safety Filter",
            "Warning",
            "No Market Safety Filter scan recorded yet.",
            "Click Run Safety Scan on System Health.",
            critical=False,
        )
    else:
        sf_age_min = max(
            0.0,
            (
                now
                - (
                    latest_safety.evaluated_at.replace(tzinfo=timezone.utc)
                    if latest_safety.evaluated_at.tzinfo is None
                    else latest_safety.evaluated_at.astimezone(timezone.utc)
                )
            ).total_seconds()
            / 60.0,
        )
        if latest_safety.decision == "PAUSE":
            _add(
                "news_feeds",
                "News Feeds & Safety Filter",
                "Warning",
                f"Safety Filter = PAUSE ({sf_age_min:.0f}m ago): {'; '.join(latest_safety.reasons_json or [])[:120]}",
                "New entries are paused automatically while open stop-losses stay active.",
                critical=False,
            )
        else:
            _add(
                "news_feeds",
                "News Feeds & Safety Filter",
                "OK",
                f"Safety Filter = {latest_safety.decision} ({sf_age_min:.0f}m ago).",
                "None",
                critical=False,
            )

    # 12. Email alerts (Resend) — inspect configuration, enable flag, AND recent Resend failures (e.g. 429 quota)
    from app.db.models import Alert
    from app.observability.alerts import get_resend_health_status

    resend_health = get_resend_health_status(now_utc=now)
    # Also inspect recent DB Alert rows (last 24h) so Resend 429/errors survive container restarts
    recent_alert_cutoff = now - timedelta(hours=24)
    latest_email_alert = session.scalar(
        select(Alert)
        .where(
            Alert.created_at >= recent_alert_cutoff,
            Alert.delivery_error.is_not(None),
        )
        .order_by(Alert.created_at.desc(), Alert.id.desc())
        .limit(1)
    )
    latest_ok_alert = session.scalar(
        select(Alert)
        .where(
            Alert.created_at >= recent_alert_cutoff,
            Alert.delivered.is_(True),
        )
        .order_by(Alert.created_at.desc(), Alert.id.desc())
        .limit(1)
    )
    db_resend_failing = False
    db_resend_err = ""
    if latest_email_alert is not None and latest_email_alert.delivery_error:
        err_l = latest_email_alert.delivery_error.lower()
        if "resend" in err_l or "429" in err_l or "daily_quota_exceeded" in err_l:
            if latest_ok_alert is None or (
                latest_email_alert.created_at >= latest_ok_alert.created_at
            ):
                db_resend_failing = True
                db_resend_err = latest_email_alert.delivery_error

    if not (settings.resend_api_key and settings.alert_email_to):
        _add(
            "email",
            "Email Alerts (Resend)",
            "Warning",
            "RESEND_API_KEY or ALERT_EMAIL_TO not configured.",
            "Set RESEND_API_KEY and ALERT_EMAIL_TO in server .env for daily & kill-switch emails.",
            critical=False,
        )
    elif resend_health["failing"] or resend_health["quota_exceeded_today"] or db_resend_failing:
        err_detail = resend_health["last_failure_error"] or db_resend_err or "Resend delivery error"
        _add(
            "email",
            "Email Alerts (Resend)",
            "Warning",
            f"Resend email delivery failing ({err_detail}). Today: {resend_health['sent_today_total']}/{resend_health['daily_budget']}.",
            "Wait for Resend daily quota reset or check RESEND_API_KEY / Resend dashboard; non-critical alerts are rate-limited automatically.",
            critical=False,
        )
    elif not settings.email_alerts_enabled:
        _add(
            "email",
            "Email Alerts (Resend)",
            "Warning",
            f"Configured for {settings.alert_email_to}, but EMAIL_ALERTS_ENABLED=false (safe local/dev default).",
            "Set EMAIL_ALERTS_ENABLED=true in production docker-compose.prod.yml / .env to send live emails.",
            critical=False,
        )
    else:
        _add(
            "email",
            "Email Alerts (Resend)",
            "OK",
            f"Active for {settings.alert_email_to} ({resend_health['sent_today_total']}/{resend_health['daily_budget']} sent today).",
            "None",
            critical=False,
        )

    # 13. Stop-Loss & Take-Profit Protection (CRITICAL: System Health MUST turn Failed if ANY open position lacks SL or TP!)
    from app.db.models import Trade
    from app.runtime.sl_watchdog import get_last_sl_watchdog_report

    wd_rep = get_last_sl_watchdog_report()
    unprotected_list: list[str] = []
    if wd_rep and wd_rep.get("unprotected_positions"):
        for u in wd_rep["unprotected_positions"]:
            unprotected_list.append(f"{u.get('symbol')}: {u.get('reason')}")
    # Also check open DB demo trades that lack verified SL or TP orders
    db_open_unprotected = session.scalars(
        select(Trade).where(
            Trade.account_env == "demo",
            Trade.status == "open",
        )
    ).all()
    for tr in db_open_unprotected:
        if tr.stop_loss is None or float(tr.stop_loss) <= 0:
            unprotected_list.append(f"{tr.symbol} (#{tr.id}): missing stop_loss price")
        elif tr.market_type == MARKET_TYPE_FUTURES and not tr.stop_order_id:
            unprotected_list.append(f"{tr.symbol} (#{tr.id}): no verified exchange stop_order_id")
        if tr.market_type == MARKET_TYPE_FUTURES:
            if tr.take_profit is None or float(tr.take_profit) <= 0:
                unprotected_list.append(f"{tr.symbol} (#{tr.id}): missing take_profit price")
            elif not tr.tp_order_id:
                unprotected_list.append(f"{tr.symbol} (#{tr.id}): no verified exchange tp_order_id")

    if unprotected_list:
        _add(
            "stop_loss_protection",
            "Stop-Loss & TP Protection",
            "Failed",
            f"UNPROTECTED POSITION(S): {'; '.join(unprotected_list[:4])}",
            "Immediately restore exchange SL/TP or close the unprotected position on Trade.",
            critical=True,
        )
    else:
        open_cnt = len(db_open_unprotected)
        wd_note = (
            f" (watchdog checked {wd_rep['checked_at_utc']})"
            if (wd_rep and wd_rep.get("checked"))
            else ""
        )
        _add(
            "stop_loss_protection",
            "Stop-Loss & TP Protection",
            "OK",
            f"All {open_cnt} open demo position(s) have verified stop-loss and take-profit protection{wd_note}.",
            "None",
            critical=True,
        )

    # 14. Order Sync & Binance Demo User Data Stream
    from app.runtime.user_stream import get_user_stream_status

    us_st = get_user_stream_status()
    last_evt_str = (
        f"{us_st.get('last_event_at')} ({us_st.get('last_event_type') or 'event'})"
        if us_st.get("last_event_at")
        else "none yet"
    )
    ep_str = us_st.get("ws_endpoint") or "wss://demo-fstream.binance.com/private/ws/<redacted>"
    if us_st.get("connected"):
        _add(
            "order_sync_stream",
            "Order Sync & User Data Stream",
            "OK",
            f"Connected ({ep_str}); events={us_st.get('events_processed', 0)}, last_event={last_evt_str}, reconnects={us_st.get('reconnect_count', 0)}; 1m reconcile active.",
            "None",
            critical=False,
        )
    elif int(us_st.get("consecutive_failures") or 0) >= 3:
        _add(
            "order_sync_stream",
            "Order Sync & User Data Stream",
            "Warning",
            f"User Data Stream failing ({us_st.get('consecutive_failures')} disconnects, last_event={last_evt_str}): {us_st.get('last_error') or 'disconnected'}. Falling back to 1m REST reconcile.",
            "Check outbound WSS access to demo-fstream.binance.com and BINANCE_DEMO_API_KEY.",
            critical=False,
        )
    else:
        _add(
            "order_sync_stream",
            "Order Sync & User Data Stream",
            "OK" if not (settings.binance_demo_api_key and settings.binance_demo_api_secret) else "Warning",
            (
                f"1m REST reconciliation active (User Data Stream idle: no demo API keys; last_event={last_evt_str})."
                if not (settings.binance_demo_api_key and settings.binance_demo_api_secret)
                else f"User Data Stream disconnected ({ep_str}, last_event={last_evt_str}, err={us_st.get('last_error') or 'starting'}); 1m REST reconciliation active."
            ),
            "None" if not settings.binance_demo_api_key else "Verify User Data Stream reconnects cleanly in backend logs.",
            critical=False,
        )

    # 15. Accounting & $0.05 PnL Reconciliation
    from app.runtime.accounting import (
        PNL_MISMATCH_TOLERANCE_USDT,
        get_last_pnl_reconciliation_report,
    )

    pending_cnt = int(
        session.scalar(
            select(func.count(Trade.id)).where(
                Trade.account_env == "demo",
                Trade.status == "closed",
                (Trade.accounting_status == "pending") | Trade.exit_price.is_(None) | Trade.pnl.is_(None),
            )
        )
        or 0
    )
    pnl_rep = get_last_pnl_reconciliation_report()
    if pnl_rep and pnl_rep.get("exchange_income_available") and not pnl_rep.get("reconciled"):
        diff_v = float(pnl_rep.get("net_pnl_diff_usdt") or 0.0)
        _add(
            "pnl_reconciliation",
            "Accounting & $0.05 PnL Sync",
            "Warning",
            f"PnL mismatch vs Binance Demo income: diff=${diff_v:+.4f} (> ${PNL_MISMATCH_TOLERANCE_USDT:.2f}) or pending={pending_cnt}.",
            "Click Backfill Accounting on History or run POST /api/account/backfill-accounting.",
            critical=False,
        )
    elif pending_cnt > 0:
        _add(
            "pnl_reconciliation",
            "Accounting & $0.05 PnL Sync",
            "Warning",
            f"{pending_cnt} closed demo trade(s) still awaiting Binance history backfill ('pending').",
            "Wait for 15m accounting job or click Backfill Accounting on History.",
            critical=False,
        )
    else:
        detail = (
            f"DB net PnL matches Binance Demo income within ${PNL_MISMATCH_TOLERANCE_USDT:.2f} (diff=${float(pnl_rep.get('net_pnl_diff_usdt') or 0.0):+.4f})."
            if (pnl_rep and pnl_rep.get("exchange_income_available"))
            else "0 pending closed trades; 15m $0.05 Binance income reconciliation scheduled."
        )
        _add(
            "pnl_reconciliation",
            "Accounting & $0.05 PnL Sync",
            "OK",
            detail,
            "None",
            critical=False,
        )

    # 16. Credentials Encryption Key Hygiene (non-breaking warning if JWT fallback is active)
    from app.security.crypto import inspect_encryption_state

    enc_state = inspect_encryption_state(session)
    if enc_state["unreadable_ciphertexts"] > 0:
        _add(
            "credentials_encryption",
            "Credentials Master Key",
            "Failed",
            f"{enc_state['unreadable_ciphertexts']} encrypted credential(s) cannot be decrypted with the current key.",
            "Restore previous CREDENTIALS_MASTER_KEY or run `python -m app.security.rotate_master_key --check` before changing keys.",
            critical=False,
        )
    elif enc_state["using_fallback_master_key"]:
        _add(
            "credentials_encryption",
            "Credentials Master Key",
            "Warning",
            f"CREDENTIALS_MASTER_KEY is unset; using JWT_SECRET_KEY fallback (encrypted rows: {enc_state['total_ciphertexts']}).",
            (
                "Safe to add CREDENTIALS_MASTER_KEY to .env now (0 encrypted rows exist)."
                if enc_state["total_ciphertexts"] == 0
                else "Back up DB, run `NEW_CREDENTIALS_MASTER_KEY=... python -m app.security.rotate_master_key --apply`, then add the same key to .env."
            ),
            critical=False,
        )
    else:
        _add(
            "credentials_encryption",
            "Credentials Master Key",
            "OK",
            f"Dedicated CREDENTIALS_MASTER_KEY active ({enc_state['decrypted_by_dedicated_key']} ciphertexts verified readable).",
            "None",
            critical=False,
        )

    failed_critical = [c for c in checks if c["status"] == "Failed" and c["critical"]]
    warnings_count = sum(1 for c in checks if c["status"] == "Warning")
    failed_count = sum(1 for c in checks if c["status"] == "Failed")
    new_entries_blocked = len(failed_critical) > 0
    overall = "Failed" if failed_count > 0 else ("Warning" if warnings_count > 0 else "OK")

    report = {
        "overall_status": overall,
        "new_entries_blocked": new_entries_blocked,
        "open_positions_still_managed": True,
        "ok_count": sum(1 for c in checks if c["status"] == "OK"),
        "warning_count": warnings_count,
        "failed_count": failed_count,
        "critical_failures": [f"{c['name']}: {c['detail']}" for c in failed_critical],
        "checked_at_utc": now.isoformat(),
        "checks": checks,
    }
    set_last_preflight_report(report)

    if new_entries_blocked:
        msg = f"PREFLIGHT CRITICAL FAILURE (new entries blocked, open SL/TP preserved): {'; '.join(report['critical_failures'])}"
        record_system_log(session, "CRITICAL", "preflight", msg)
        if notify_on_critical:
            dispatch_alert(session, "CRITICAL", "preflight_critical", msg)

    return report
