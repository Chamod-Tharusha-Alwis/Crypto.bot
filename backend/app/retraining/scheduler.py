"""APScheduler setup: hourly UTC demo loop (minute 1), daily 20:00 Asia/Colombo email, weekly retraining."""

from __future__ import annotations

import logging
from typing import Callable

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.db.session import get_session_factory
from app.observability.daily_report import send_daily_summary_email
from app.retraining.service import retrain_and_maybe_promote
from app.runtime.supervisor import DemoTradingSupervisor
from app.safety import MARKET_TYPE_FUTURES, MARKET_TYPE_MT5_DEMO, MARKET_TYPE_SPOT

logger = logging.getLogger(__name__)

DEFAULT_RETRAIN_TARGETS: tuple[tuple[str, str, str], ...] = (
    ("BTCUSDT", MARKET_TYPE_FUTURES, "1h"),
    ("BTCUSDT", MARKET_TYPE_SPOT, "1h"),
    ("XAUUSD", MARKET_TYPE_MT5_DEMO, "1h"),
)


def run_weekly_retraining_cycle(
    targets: tuple[tuple[str, str, str], ...] = DEFAULT_RETRAIN_TARGETS,
) -> list[dict[str, object]]:
    """Run retraining & unseen-data promotion checks for each separated (symbol, market_type)."""
    results: list[dict[str, object]] = []
    session_factory = get_session_factory()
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
                results.append(
                    {
                        "symbol": symbol,
                        "market_type": market_type,
                        "status": "error",
                        "error": str(exc),
                    }
                )
    return results


def run_daily_summary_job() -> dict[str, object]:
    """Scheduled daily 20:00 Asia/Colombo summary email job (always runs even with 0 trades)."""
    with get_session_factory()() as session:
        return send_daily_summary_email(session)


def run_hourly_demo_trading_job() -> dict[str, object]:
    """Scheduled hourly UTC job (at minute 1 after 1h candles close):
    (a) collect closed 1h BTCUSDT futures/spot + funding + top-30 futures,
    (b) run Market Safety Filter,
    (c) run DemoTradingSupervisor for all bots with running=True.
    """
    with get_session_factory()() as session:
        return DemoTradingSupervisor().run_hourly_cycle(session=session)


def run_30m_auto_trading_job() -> dict[str, object]:
    """Scheduled 30-minute UTC job (at :01 and :31 UTC after 30m candles close):
    auto-collect & fill missing 30m candles, auto-close SL/TP/time-limit exits,
    run Market Safety Filter, and execute running demo bots."""
    with get_session_factory()() as session:
        return DemoTradingSupervisor().run_30m_auto_cycle(session=session)


def run_daily_retraining_job() -> dict[str, object]:
    """Daily 00:15 UTC universal 30m cross-coin retraining; promotes ONLY if better on unseen OOS data."""
    from app.scanner.all_coin import train_universal_cross_coin_model

    with get_session_factory()() as session:
        try:
            mv = train_universal_cross_coin_model(session=session, timeframe="30m")
            return {
                "symbol": mv.symbol,
                "timeframe": mv.timeframe,
                "version_tag": mv.version_tag,
                "status": mv.status,
                "approved_for_auto": mv.approved_for_auto,
                "decision_reason": mv.decision_reason,
            }
        except Exception as exc:
            logger.warning("Daily 30m universal retraining skipped/failed: %s", exc)
            return {"status": "error", "error": str(exc)}


def create_weekly_scheduler(
    job_func: Callable[[], object] = run_weekly_retraining_cycle,
    daily_email_func: Callable[[], object] = run_daily_summary_job,
    hourly_trading_func: Callable[[], object] = run_hourly_demo_trading_job,
    auto_30m_func: Callable[[], object] = run_30m_auto_trading_job,
    daily_retrain_func: Callable[[], object] = run_daily_retraining_job,
) -> BackgroundScheduler:
    """Create BackgroundScheduler with:
    1. 30-minute UTC Auto Run (:01 and :31 UTC after 30m candle close)
    2. Hourly UTC trading/collection/safety scan at minute 1
    3. Daily 00:15 UTC universal model retraining (replace only if better OOS)
    4. Daily 20:00 Asia/Colombo summary email via Resend
    5. Weekly Sunday 01:00 UTC per-symbol model retraining
    """
    scheduler = BackgroundScheduler(timezone="UTC")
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
