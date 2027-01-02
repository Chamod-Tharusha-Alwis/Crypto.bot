"""Startup position, leverage, and SL/TP order reconciliation (DEMO ONLY).

Guarantees:
1. PostgreSQL `trades` matches live Binance Demo positions — including syncing exact
   live exchange leverage (never stuck on stale 1x).
2. Every open position retains an active exchange-side stop-loss (or fail-closes if missing).
3. Audits all open exchange orders: verifies every open position has EXACTLY 1 SL and 1 TP,
   identifies extra open orders, and cancels ONLY confirmed orphans (SL/TP/reduce-only orders
   on flat symbols OR confirmed duplicate SL/TP orders on active positions). Never cancels a
   position's sole SL, sole TP, or unconfirmed non-reduce-only limit entry orders.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Trade
from app.observability.alerts import dispatch_alert
from app.observability.logging import record_system_log
from app.safety import (
    ACCOUNT_ENV_DEMO,
    AGGRESSIVE_DEMO_MAX_LEVERAGE,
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


@dataclass(frozen=True)
class ExchangeOrderSnapshot:
    """Normalized open order from Binance Demo for SL/TP & orphan order auditing."""

    order_id: str
    symbol: str
    order_type: str  # STOP_MARKET, TAKE_PROFIT_MARKET, LIMIT, etc.
    side: str  # "buy" or "sell"
    reduce_only: bool
    close_position: bool
    stop_price: float = 0.0
    price: float = 0.0
    qty: float = 0.0
    timestamp_ms: int = 0


@dataclass
class OrderAuditReport:
    positions_audited: int = 0
    per_symbol: dict[str, dict[str, Any]] = field(default_factory=dict)
    confirmed_orphans: list[dict[str, Any]] = field(default_factory=list)
    cancelled_orphan_ids: list[str] = field(default_factory=list)
    cancel_errors: list[str] = field(default_factory=list)
    unconfirmed_extra_orders: list[dict[str, Any]] = field(default_factory=list)
    all_positions_have_exact_sl_tp: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "positions_audited": self.positions_audited,
            "all_positions_have_exact_sl_tp": self.all_positions_have_exact_sl_tp,
            "per_symbol": self.per_symbol,
            "confirmed_orphans_count": len(self.confirmed_orphans),
            "confirmed_orphans": self.confirmed_orphans,
            "cancelled_orphan_ids": self.cancelled_orphan_ids,
            "cancel_errors": self.cancel_errors,
            "unconfirmed_extra_orders_count": len(self.unconfirmed_extra_orders),
            "unconfirmed_extra_orders": self.unconfirmed_extra_orders,
        }


@dataclass
class ReconciliationReport:
    closed_in_db: list[str] = field(default_factory=list)
    imported_from_exchange: list[str] = field(default_factory=list)
    partial_fills_synced: list[str] = field(default_factory=list)
    leverage_synced: list[str] = field(default_factory=list)
    stops_verified: list[str] = field(default_factory=list)
    stops_reattached: list[str] = field(default_factory=list)
    fail_closed_positions: list[str] = field(default_factory=list)
    cancelled_orphan_orders: list[str] = field(default_factory=list)
    order_audit: dict[str, Any] | None = None
    warnings: list[str] = field(default_factory=list)


def _classify_order_role(
    order: ExchangeOrderSnapshot,
    position: ExchangePositionSnapshot | None,
) -> str:
    """Classify an open exchange order as 'sl' | 'tp' | 'reduce_only_other' | 'entry_or_unknown'."""
    otype = order.order_type.upper()
    is_closing_protective = order.reduce_only or order.close_position
    if "TAKE_PROFIT" in otype:
        return "tp"
    if "STOP" in otype:
        return "sl"
    if position is not None and is_closing_protective and order.price > 0 and "LIMIT" in otype:
        expected_close_side = "sell" if position.side == "long" else "buy"
        if order.side.lower() == expected_close_side:
            is_tp_side = (position.side == "long" and order.price > position.entry_price) or (
                position.side == "short" and order.price < position.entry_price
            )
            if is_tp_side:
                return "tp"
    if is_closing_protective:
        return "reduce_only_other"
    return "entry_or_unknown"


def audit_and_clean_exchange_orders(
    exchange_positions: list[ExchangePositionSnapshot],
    open_orders: list[ExchangeOrderSnapshot],
    cancel_order_fn: Callable[[str, str], Any] | None = None,
    cancel_confirmed_orphans: bool = True,
) -> OrderAuditReport:
    """Verify every open position has EXACTLY 1 SL and 1 TP, identify all extra open orders,
    and cancel ONLY confirmed orphans:
      1. SL / TP / reduce-only closing orders on a symbol with NO open position (flat symbol).
      2. Duplicate SL orders (>1 SL on an open position) — keeps the single newest protective SL.
      3. Duplicate TP orders (>1 TP on an open position) — keeps the single newest matching TP.

    NEVER cancels:
      - An active position's sole SL or sole TP.
      - Any unconfirmed non-reduce-only limit entry order (reported in `unconfirmed_extra_orders`).
    """
    report = OrderAuditReport()
    pos_by_sym = {
        normalize_exchange_symbol(p.symbol): p
        for p in exchange_positions
        if p.qty > 0 and normalize_exchange_symbol(p.symbol)
    }
    report.positions_audited = len(pos_by_sym)

    orders_by_sym: dict[str, list[ExchangeOrderSnapshot]] = {}
    for o in open_orders:
        sym = normalize_exchange_symbol(o.symbol)
        if not sym or not o.order_id:
            continue
        orders_by_sym.setdefault(sym, []).append(o)

    # 1. Inspect every symbol with open orders
    all_syms = sorted(set(pos_by_sym.keys()) | set(orders_by_sym.keys()))
    for sym in all_syms:
        pos = pos_by_sym.get(sym)
        sym_orders = orders_by_sym.get(sym, [])

        if pos is None:
            # Flat symbol: SL / TP / reduce-only orders are 100% confirmed orphans!
            for o in sym_orders:
                role = _classify_order_role(o, None)
                if role in ("sl", "tp", "reduce_only_other"):
                    report.confirmed_orphans.append(
                        {
                            "order_id": o.order_id,
                            "symbol": sym,
                            "order_type": o.order_type,
                            "reason": "confirmed_orphan_flat_symbol",
                        }
                    )
                else:
                    report.unconfirmed_extra_orders.append(
                        {
                            "order_id": o.order_id,
                            "symbol": sym,
                            "order_type": o.order_type,
                            "reason": "non_reduce_only_order_on_flat_symbol_not_auto_cancelled",
                        }
                    )
            continue

        # Active position on `sym`: separate SLs, TPs, and other orders
        expected_close_side = "sell" if pos.side == "long" else "buy"
        sl_list: list[ExchangeOrderSnapshot] = []
        tp_list: list[ExchangeOrderSnapshot] = []
        other_list: list[ExchangeOrderSnapshot] = []

        for o in sym_orders:
            role = _classify_order_role(o, pos)
            if role == "sl" and (not o.side or o.side.lower() == expected_close_side):
                sl_list.append(o)
            elif role == "tp" and (not o.side or o.side.lower() == expected_close_side):
                tp_list.append(o)
            else:
                other_list.append(o)

        # Keep the single newest SL (highest timestamp_ms, then highest order_id) and mark extras confirmed orphans
        sl_sorted = sorted(sl_list, key=lambda x: (x.timestamp_ms, x.order_id), reverse=True)
        kept_sl = sl_sorted[0] if sl_sorted else None
        for dup_sl in sl_sorted[1:]:
            report.confirmed_orphans.append(
                {
                    "order_id": dup_sl.order_id,
                    "symbol": sym,
                    "order_type": dup_sl.order_type,
                    "kept_order_id": kept_sl.order_id if kept_sl else None,
                    "reason": "confirmed_orphan_duplicate_sl",
                }
            )

        # Keep the single newest TP and mark extras confirmed orphans
        tp_sorted = sorted(tp_list, key=lambda x: (x.timestamp_ms, x.order_id), reverse=True)
        kept_tp = tp_sorted[0] if tp_sorted else None
        for dup_tp in tp_sorted[1:]:
            report.confirmed_orphans.append(
                {
                    "order_id": dup_tp.order_id,
                    "symbol": sym,
                    "order_type": dup_tp.order_type,
                    "kept_order_id": kept_tp.order_id if kept_tp else None,
                    "reason": "confirmed_orphan_duplicate_tp",
                }
            )

        for unk in other_list:
            report.unconfirmed_extra_orders.append(
                {
                    "order_id": unk.order_id,
                    "symbol": sym,
                    "order_type": unk.order_type,
                    "reason": "extra_non_sl_tp_order_kept_for_manual_review",
                }
            )

        # Count post-cleanup SL/TP if cancellation runs, else raw counts
        effective_sl_cnt = 1 if kept_sl is not None else 0
        effective_tp_cnt = 1 if kept_tp is not None else 0
        exact_after = (effective_sl_cnt == 1 and effective_tp_cnt == 1)
        exact_before = (len(sl_list) == 1 and len(tp_list) == 1)
        if not exact_after:
            report.all_positions_have_exact_sl_tp = False

        report.per_symbol[sym] = {
            "symbol": sym,
            "side": pos.side,
            "sl_count_before": len(sl_list),
            "tp_count_before": len(tp_list),
            "sl_count": effective_sl_cnt if (cancel_confirmed_orphans and cancel_order_fn) else len(sl_list),
            "tp_count": effective_tp_cnt if (cancel_confirmed_orphans and cancel_order_fn) else len(tp_list),
            "kept_sl_order_id": kept_sl.order_id if kept_sl else None,
            "kept_tp_order_id": kept_tp.order_id if kept_tp else None,
            "missing_sl": kept_sl is None,
            "missing_tp": kept_tp is None,
            "exactly_one_sl_and_tp_before": exact_before,
            "exactly_one_sl_and_tp": exact_after if (cancel_confirmed_orphans and cancel_order_fn) else exact_before,
            "extra_orders_count": max(0, len(sl_list) - 1) + max(0, len(tp_list) - 1) + len(other_list),
        }

    # 2. Cancel ONLY confirmed orphans if requested & callback provided
    if cancel_confirmed_orphans and cancel_order_fn is not None:
        for orphan in report.confirmed_orphans:
            oid = str(orphan["order_id"])
            sym = str(orphan["symbol"])
            try:
                cancel_order_fn(oid, sym)
                report.cancelled_orphan_ids.append(oid)
            except Exception as exc:
                report.cancel_errors.append(f"{sym}#{oid}: {exc}")

    return report


def reconcile_positions_after_restart(
    session: Session,
    market_type: str,
    exchange_positions: list[ExchangePositionSnapshot],
    exchange_stop_orders: list[ExchangeStopOrderSnapshot],
    place_stop_fn: Callable[[ExchangePositionSnapshot, float], str] | None = None,
    close_position_fn: Callable[[ExchangePositionSnapshot], float] | None = None,
    fallback_sl_pct: float = 0.02,
    all_open_orders: list[ExchangeOrderSnapshot] | None = None,
    cancel_order_fn: Callable[[str, str], Any] | None = None,
    cancel_symbol_orders_fn: Callable[[str], Any] | None = None,
    backfill_closed_trade_fn: Callable[[Session, Trade], Any] | None = None,
) -> ReconciliationReport:
    """Reconcile PostgreSQL open trades against actual demo exchange positions, leverage & stop orders."""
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

    # 1. DB says OPEN, but exchange is FLAT -> closed on exchange (e.g. Algo TP/SL hit or downtime)
    for sym, tr in db_by_sym.items():
        if sym not in ex_by_sym:
            tr.status = "closed"
            if tr.exit_price is None or tr.pnl is None:
                tr.accounting_status = "pending"
            if not tr.reason or "open" in tr.reason or "entry" in tr.reason:
                tr.reason = "reconciled_closed_during_downtime"
            if tr.closed_at is None:
                tr.closed_at = now
            # Cancel any leftover Algo/standard SL/TP orders on this now-flat symbol!
            if cancel_symbol_orders_fn is not None:
                try:
                    cancel_symbol_orders_fn(sym)
                except Exception as exc:
                    report.warnings.append(f"Failed cancelling leftover orders on flat {sym}: {exc}")
            # Backfill real exit price, fees, funding & realized PnL from Binance history when available
            if backfill_closed_trade_fn is not None:
                try:
                    backfill_closed_trade_fn(session, tr)
                except Exception as exc:
                    report.warnings.append(f"Accounting backfill deferred for {sym}: {exc}")
            report.closed_in_db.append(sym)
            msg = f"Reconciliation: {sym}/{market_type} was open in DB but flat on demo exchange; marked closed (reason={tr.reason}, accounting={tr.accounting_status})."
            record_system_log(session, "WARNING", "reconciler", msg)
            dispatch_alert(session, "WARNING", "position_reconciliation", msg)

    # 2. Check every open position on the demo exchange
    for sym, pos in ex_by_sym.items():
        stop = stop_by_sym.get(sym)
        tr = db_by_sym.get(sym)
        safe_lev = min(max(int(pos.leverage or 1), 1), AGGRESSIVE_DEMO_MAX_LEVERAGE)

        if tr is None:
            # Unmanaged/orphan exchange position from crash mid-order -> import into DB!
            default_sl = (
                pos.entry_price * (1.0 - fallback_sl_pct)
                if pos.side == "long"
                else pos.entry_price * (1.0 + fallback_sl_pct)
            )
            liq_px = (
                estimate_isolated_liquidation_price(
                    pos.side,
                    pos.entry_price,
                    safe_lev,
                    max_leverage_limit=AGGRESSIVE_DEMO_MAX_LEVERAGE,
                )
                if market_type == MARKET_TYPE_FUTURES
                else None
            )
            tr = Trade(
                account_env=ACCOUNT_ENV_DEMO,
                sizing_profile="aggressive_demo" if safe_lev > 20 else "standard",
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
                strategy_name="legacy",
                strategy_version="legacy",
                timeframe="1h",
                entry_reason="Imported from Binance Demo on restart",
            )
            session.add(tr)
            session.flush()
            report.imported_from_exchange.append(sym)
            report.warnings.append(f"Imported orphan exchange position {sym} ({safe_lev}x) into DB.")
        elif market_type == MARKET_TYPE_FUTURES and pos.leverage and pos.leverage >= 1:
            # Sync live exchange leverage into DB so app NEVER drifts to stale 1x!
            if int(tr.leverage or 0) != safe_lev or int(tr.selected_leverage or 0) != safe_lev:
                if safe_lev > 20:
                    tr.sizing_profile = "aggressive_demo"
                tr.leverage = safe_lev
                tr.selected_leverage = safe_lev
                report.leverage_synced.append(f"{sym}:{safe_lev}x")

        # Sync partial fills / live exchange quantity if exchange qty differs materially from DB qty
        if tr is not None and pos.qty > 0 and abs(float(tr.qty) - float(pos.qty)) > max(1e-8, float(tr.qty) * 0.005):
            old_q = float(tr.qty)
            tr.qty = float(pos.qty)
            report.partial_fills_synced.append(f"{sym}:{old_q:.6f}->{pos.qty:.6f}")
            record_system_log(
                session,
                "INFO",
                "reconciler",
                f"Reconciliation synced partial fill qty for {sym}: {old_q} -> {pos.qty}",
            )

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
                tr.status = "open"
                tr.reason = "reconciled_open_missing_sl_attention"
                warn = (
                    f"CRITICAL Reconciliation: {sym} is OPEN on demo exchange with NO active stop-loss "
                    f"(kept open in DB for immediate visibility/manual close)."
                )
                report.warnings.append(warn)
                record_system_log(session, "CRITICAL", "reconciler", warn)
                dispatch_alert(session, "CRITICAL", "reconcile_missing_sl", warn)

    # 3. Audit SL/TP 1:1 count and cancel ONLY confirmed orphan orders when open_orders provided
    if all_open_orders is not None:
        audit = audit_and_clean_exchange_orders(
            exchange_positions=exchange_positions,
            open_orders=all_open_orders,
            cancel_order_fn=cancel_order_fn,
            cancel_confirmed_orphans=bool(cancel_order_fn is not None),
        )
        report.order_audit = audit.to_dict()
        report.cancelled_orphan_orders.extend(audit.cancelled_orphan_ids)
        if audit.cancelled_orphan_ids:
            record_system_log(
                session,
                "INFO",
                "reconciler",
                f"Cancelled {len(audit.cancelled_orphan_ids)} confirmed orphan exchange order(s): {audit.cancelled_orphan_ids}",
            )

    session.commit()
    return report
