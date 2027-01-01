"""Startup position and stop-loss reconciliation after restart (DEMO ONLY).

Ensures PostgreSQL `trades` matches actual open demo exchange positions and guarantees
every open position retains an active exchange-side stop-loss (or fail-closes if missing).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Trade
from app.observability.alerts import dispatch_alert
from app.observability.logging import record_system_log
from app.safety import (
    ACCOUNT_ENV_DEMO,
    FUTURES_MAX_LEVERAGE,
    MARKET_TYPE_FUTURES,
    estimate_isolated_liquidation_price,
)


def normalize_exchange_symbol(raw: str | None) -> str:
    """Normalize CCXT/Binance symbols like 'BTC/USDT:USDT', 'BTC/USDT', or 'btcusdt' to 'BTCUSDT'."""
    if not raw:
        return ""
    s = str(raw).strip().upper()
    if ":" in s:
        s = s.split(":", 1)[0]
    return s.replace("/", "").replace("-", "")


@dataclass(frozen=True)
class ExchangePositionSnapshot:
    symbol: str
    side: str  # "long" or "short"
    qty: float
    entry_price: float
    leverage: int = 2
    margin_mode: str = "isolated"


@dataclass(frozen=True)
class ExchangeStopOrderSnapshot:
    order_id: str
    symbol: str
    stop_price: float
    qty: float


@dataclass
class ReconciliationReport:
    closed_in_db: list[str] = field(default_factory=list)
    imported_from_exchange: list[str] = field(default_factory=list)
    stops_verified: list[str] = field(default_factory=list)
    stops_reattached: list[str] = field(default_factory=list)
    fail_closed_positions: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def reconcile_positions_after_restart(
    session: Session,
    market_type: str,
    exchange_positions: list[ExchangePositionSnapshot],
    exchange_stop_orders: list[ExchangeStopOrderSnapshot],
    place_stop_fn: Callable[[ExchangePositionSnapshot, float], str] | None = None,
    close_position_fn: Callable[[ExchangePositionSnapshot], float] | None = None,
    fallback_sl_pct: float = 0.02,
) -> ReconciliationReport:
    """Reconcile PostgreSQL open trades against actual demo exchange positions & stop orders."""
    now = datetime.now(timezone.utc)
    report = ReconciliationReport()

    db_open_trades = list(
        session.scalars(
            select(Trade).where(
                Trade.account_env == ACCOUNT_ENV_DEMO,
                Trade.market_type == market_type,
                Trade.status == "open",
            )
        ).all()
    )
    db_by_sym = {normalize_exchange_symbol(t.symbol): t for t in db_open_trades}
    ex_by_sym = {
        normalize_exchange_symbol(p.symbol): p
        for p in exchange_positions
        if p.qty > 0 and normalize_exchange_symbol(p.symbol)
    }
    stop_by_sym = {
        normalize_exchange_symbol(s.symbol): s
        for s in exchange_stop_orders
        if s.stop_price > 0 and normalize_exchange_symbol(s.symbol)
    }

    # 1. DB says OPEN, but exchange is FLAT -> closed while offline (e.g. SL/TP hit during restart)
    for sym, tr in db_by_sym.items():
        if sym not in ex_by_sym:
            tr.status = "closed"
            tr.reason = "reconciled_closed_during_downtime"
            tr.closed_at = now
            report.closed_in_db.append(sym)
            msg = f"Reconciliation: {sym}/{market_type} was open in DB but flat on demo exchange; marked closed."
            record_system_log(session, "WARNING", "reconciler", msg)
            dispatch_alert(session, "WARNING", "position_reconciliation", msg)

    # 2. Check every open position on the demo exchange
    for sym, pos in ex_by_sym.items():
        stop = stop_by_sym.get(sym)
        tr = db_by_sym.get(sym)

        if tr is None:
            # Unmanaged/orphan exchange position from crash mid-order -> import into DB!
            safe_lev = min(max(int(pos.leverage), 1), FUTURES_MAX_LEVERAGE)
            default_sl = (
                pos.entry_price * (1.0 - fallback_sl_pct)
                if pos.side == "long"
                else pos.entry_price * (1.0 + fallback_sl_pct)
            )
            liq_px = (
                estimate_isolated_liquidation_price(pos.side, pos.entry_price, safe_lev)
                if market_type == MARKET_TYPE_FUTURES
                else None
            )
            tr = Trade(
                account_env=ACCOUNT_ENV_DEMO,
                symbol=sym,
                broker=f"binance_demo_{market_type}",
                market_type=market_type,
                leverage=safe_lev if market_type == MARKET_TYPE_FUTURES else 1,
                selected_leverage=safe_lev if market_type == MARKET_TYPE_FUTURES else 1,
                margin_mode="isolated" if market_type == MARKET_TYPE_FUTURES else "cash",
                side=pos.side,
                qty=pos.qty,
                entry_price=pos.entry_price,
                stop_loss=stop.stop_price if stop else default_sl,
                liquidation_price=liq_px,
                stop_order_id=stop.order_id if stop else None,
                status="open",
                reason="reconciled_imported_on_restart",
            )
            session.add(tr)
            session.flush()
            report.imported_from_exchange.append(sym)
            report.warnings.append(f"Imported orphan exchange position {sym} into DB.")

        # Verify exchange stop-loss exists and stays active!
        if stop is not None:
            tr.stop_order_id = stop.order_id
            tr.stop_loss = stop.stop_price
            report.stops_verified.append(sym)
        else:
            # Open position has NO exchange stop-loss -> try to re-attach; otherwise FAIL-CLOSE!
            target_sl = tr.stop_loss if tr.stop_loss > 0 else (
                pos.entry_price * (1.0 - fallback_sl_pct)
                if pos.side == "long"
                else pos.entry_price * (1.0 + fallback_sl_pct)
            )
            reattached_id: str | None = None
            if place_stop_fn is not None:
                try:
                    reattached_id = place_stop_fn(pos, target_sl)
                except Exception as exc:
                    report.warnings.append(f"Failed to re-attach SL for {sym}: {exc}")

            if reattached_id:
                tr.stop_order_id = reattached_id
                tr.stop_loss = target_sl
                report.stops_reattached.append(sym)
                msg = f"Reconciliation: re-attached missing exchange stop-loss ({reattached_id}) for {sym}."
                record_system_log(session, "WARNING", "reconciler", msg)
                dispatch_alert(session, "WARNING", "stop_loss_reattached", msg)
            elif close_position_fn is not None:
                # Fail-close unprotected position immediately on the exchange!
                exit_px = float(close_position_fn(pos))
                entry_px = float(tr.entry_price or 0.0)
                qty_v = float(tr.qty or 0.0)
                raw_pnl = (
                    (exit_px - entry_px) * qty_v
                    if tr.side == "long"
                    else (entry_px - exit_px) * qty_v
                )
                net_pnl = raw_pnl - float(tr.fee or 0.0) - float(tr.funding_paid or 0.0)
                notional = entry_px * qty_v
                tr.status = "closed"
                tr.exit_price = exit_px
                tr.pnl = round(net_pnl, 6)
                tr.pnl_pct = round(net_pnl / notional, 6) if notional > 0 else 0.0
                tr.reason = "reconciled_fail_close_missing_sl"
                tr.closed_at = now
                report.fail_closed_positions.append(sym)
                msg = (
                    f"CRITICAL Reconciliation FAIL-CLOSE: {sym} had open demo position with NO "
                    f"exchange stop-loss; closed position immediately."
                )
                record_system_log(session, "CRITICAL", "reconciler", msg)
                dispatch_alert(session, "CRITICAL", "reconcile_fail_close", msg)
            else:
                # Exchange position is STILL open without a stop-loss and no close callback was given;
                # NEVER mark it closed in DB while open on exchange — keep visible and alert loudly!
                tr.status = "open"
                tr.reason = "reconciled_open_missing_sl_attention"
                warn = (
                    f"CRITICAL Reconciliation: {sym} is OPEN on demo exchange with NO active stop-loss "
                    f"(kept open in DB for immediate visibility/manual close)."
                )
                report.warnings.append(warn)
                record_system_log(session, "CRITICAL", "reconciler", warn)
                dispatch_alert(session, "CRITICAL", "reconcile_missing_sl", warn)

    session.commit()
    return report
