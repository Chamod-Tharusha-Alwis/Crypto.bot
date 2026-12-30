"""24/7 crash-resilient runtime supervisor with heartbeat persistence and safety-filter loop."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable

from sqlalchemy.orm import Session

from app.analysis.news import NewsFeedSnapshot, fetch_untrusted_news_snapshot
from app.analysis.safety_filter import (
    SafetyFilterDecision,
    evaluate_market_safety,
    persist_and_notify_safety_decision,
)
from app.db.models import RuntimeHeartbeat
from app.observability.alerts import dispatch_alert
from app.observability.logging import record_system_log, redact_text
from app.runtime.reconciler import (
    ExchangePositionSnapshot,
    ExchangeStopOrderSnapshot,
    ReconciliationReport,
    reconcile_positions_after_restart,
)


def update_heartbeat(
    session: Session,
    worker_name: str,
    status: str = "running",
    last_decision: str | None = None,
    reconciled: bool = False,
    last_error: str | None = None,
) -> RuntimeHeartbeat:
    now = datetime.now(timezone.utc)
    hb = session.get(RuntimeHeartbeat, worker_name)
    if hb is None:
        hb = RuntimeHeartbeat(
            worker_name=worker_name,
            status=status,
            last_heartbeat_at=now,
            last_reconciled_at=now if reconciled else None,
            last_decision=last_decision,
            cycle_count=1,
            last_error=redact_text(last_error) if last_error else None,
        )
        session.add(hb)
    else:
        hb.status = status
        hb.last_heartbeat_at = now
        if reconciled:
            hb.last_reconciled_at = now
        if last_decision is not None:
            hb.last_decision = last_decision
        hb.cycle_count += 1
        hb.last_error = redact_text(last_error) if last_error else None
    session.commit()
    session.refresh(hb)
    return hb


class RuntimeSupervisor:
    """Manages startup reconciliation, 24/7 guarded safety-filter scans, and heartbeat persistence."""

    def __init__(self, worker_name: str = "demo_trading_supervisor") -> None:
        self.worker_name = worker_name

    def startup_reconcile(
        self,
        session: Session,
        market_type: str,
        exchange_positions: list[ExchangePositionSnapshot],
        exchange_stop_orders: list[ExchangeStopOrderSnapshot],
        place_stop_fn=None,
        close_position_fn=None,
    ) -> ReconciliationReport:
        report = reconcile_positions_after_restart(
            session=session,
            market_type=market_type,
            exchange_positions=exchange_positions,
            exchange_stop_orders=exchange_stop_orders,
            place_stop_fn=place_stop_fn,
            close_position_fn=close_position_fn,
        )
        update_heartbeat(session, self.worker_name, status="reconciled", reconciled=True)
        return report

    def run_guarded_scan_cycle(
        self,
        session: Session,
        latest_candle_close_utc: datetime | None,
        atr_pct_14: float | None = None,
        atr_zscore_72: float | None = None,
        last_bar_abs_return: float | None = None,
        news_fetcher: Callable[[], NewsFeedSnapshot] = fetch_untrusted_news_snapshot,
        symbol: str = "PORTFOLIO",
        now_utc: datetime | None = None,
        notify_email: bool = True,
    ) -> SafetyFilterDecision:
        """Run one 24/7 safety-filter & scan cycle; never crashes the worker loop on transient errors."""
        now = now_utc or datetime.now(timezone.utc)
        try:
            news_snapshot = news_fetcher()
            decision = evaluate_market_safety(
                now_utc=now,
                latest_candle_close_utc=latest_candle_close_utc,
                atr_pct_14=atr_pct_14,
                atr_zscore_72=atr_zscore_72,
                last_bar_abs_return=last_bar_abs_return,
                news_snapshot=news_snapshot,
            )
            persist_and_notify_safety_decision(
                session=session,
                decision=decision,
                symbol=symbol,
                notify_email=notify_email,
            )
            update_heartbeat(
                session,
                self.worker_name,
                status="running",
                last_decision=decision.decision,
                last_error=None,
            )
            return decision
        except Exception as exc:
            err_msg = redact_text(f"Supervisor scan cycle error: {exc}")
            record_system_log(session, "ERROR", "supervisor", err_msg)
            dispatch_alert(session, "CRITICAL", "supervisor_error", err_msg)
            update_heartbeat(
                session,
                self.worker_name,
                status="degraded",
                last_decision="PAUSE",
                last_error=err_msg,
            )
            # Fail-safe: return PAUSE on unhandled supervisor error while preserving active stops!
            return SafetyFilterDecision(
                decision="PAUSE",
                size_multiplier=0.0,
                reasons=[f"Supervisor fail-safe PAUSE after error: {err_msg}"],
                active_stop_losses_preserved=True,
                evaluated_at_utc=now,
            )
