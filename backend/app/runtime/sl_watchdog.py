"""Section 1 (Highest Priority): Stop-Loss Protection Watchdog (Entry, Startup, and Every 1 Minute).

Guarantees:
1. Checks BOTH standard open orders AND Binance Algo/Conditional open orders
   (`/fapi/v1/openAlgoOrders`), eliminating false-alarm missing-SL alerts on Binance Demo.
2. If an open position genuinely lacks a verified exchange stop-loss:
   a) If current mark price has ALREADY passed the target stop-loss -> immediately
      market-closes the position reduce-only, alerts by email, and marks System Health.
   b) Otherwise attempts to restore the stop-loss ONCE (with -4120 Algo Order fallback).
   c) If restoring fails -> immediately closes reduce-only and alerts by email.
   d) If closing ALSO fails -> records position as `unprotected`, turning System Health
      to `Failed` (critical) and blocking all new entries.
"""

from __future__ import annotations

from datetime import datetime, timezone
import threading
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import Trade
from app.execution.binance_demo import (
    BinanceDemoExecutor,
    _ccxt_symbol,
    build_binance_demo_client,
    cancel_all_symbol_exit_orders,
)
from app.observability.alerts import dispatch_alert
from app.observability.logging import record_system_log, redact_text
from app.runtime.reconciler import normalize_exchange_symbol
from app.safety import (
    ACCOUNT_ENV_DEMO,
    AGGRESSIVE_DEMO_MAX_LEVERAGE,
    MARKET_TYPE_FUTURES,
    assert_paper_demo_mode,
    assert_stop_before_liquidation,
)

SL_WATCHDOG_WORKER_NAME = "sl_protection_watchdog_1m"

_watchdog_lock = threading.Lock()
_last_watchdog_report: dict[str, Any] | None = None


def set_last_sl_watchdog_report(report: dict[str, Any] | None) -> None:
    global _last_watchdog_report
    with _watchdog_lock:
        _last_watchdog_report = report


def get_last_sl_watchdog_report() -> dict[str, Any] | None:
    with _watchdog_lock:
        return dict(_last_watchdog_report) if _last_watchdog_report is not None else None


def verify_and_protect_open_positions(
    session: Session,
    futures_exchange: Any | None = None,
    fallback_sl_pct: float = 0.02,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Verify every open Binance Demo Futures position has a live exchange SL (standard OR Algo).

    If missing:
    - If mark price already passed SL -> close reduce-only immediately + CRITICAL alert.
    - Else restore SL ONCE -> WARNING alert; if restore fails -> close reduce-only + CRITICAL alert.
    - Any position still unprotected after recovery -> recorded in `unprotected_positions`
      which turns System Health to `Failed`.
    """
    assert_paper_demo_mode(get_settings().trading_mode)
    now = now_utc or datetime.now(timezone.utc)
    settings = get_settings()

    if futures_exchange is None and not (
        settings.binance_demo_api_key and settings.binance_demo_api_secret
    ):
        rep = {
            "checked": False,
            "checked_at_utc": now.isoformat(),
            "reason": "Binance Demo API keys not configured.",
            "open_positions": 0,
            "protected_symbols": [],
            "restored_symbols": [],
            "closed_reduce_only_symbols": [],
            "unprotected_positions": [],
        }
        set_last_sl_watchdog_report(rep)
        return rep

    from app.api.live_market import fetch_live_demo_exchange_positions

    ex = futures_exchange or build_binance_demo_client(MARKET_TYPE_FUTURES)
    pos_map, ord_map, ok = fetch_live_demo_exchange_positions(futures_exchange=ex)
    if not ok:
        rep = {
            "checked": False,
            "checked_at_utc": now.isoformat(),
            "reason": "Exchange positions check failed.",
            "open_positions": 0,
            "protected_symbols": [],
            "restored_symbols": [],
            "closed_reduce_only_symbols": [],
            "unprotected_positions": [],
        }
        set_last_sl_watchdog_report(rep)
        return rep

    db_open_map = {
        normalize_exchange_symbol(t.symbol): t
        for t in session.scalars(
            select(Trade).where(
                Trade.account_env == ACCOUNT_ENV_DEMO,
                Trade.market_type == MARKET_TYPE_FUTURES,
                Trade.status == "open",
            )
        ).all()
    }

    protected: list[str] = []
    restored: list[str] = []
    closed_reduce_only: list[str] = []
    unprotected: list[dict[str, Any]] = []

    executor = BinanceDemoExecutor(market_type=MARKET_TYPE_FUTURES, exchange=ex)

    for sym, pos in sorted(pos_map.items()):
        ord_info = ord_map.get(sym, {})
        has_sl = bool(ord_info.get("sl_verified_on_exchange")) and int(ord_info.get("sl_order_count", 0)) >= 1
        has_tp = bool(ord_info.get("tp_verified_on_exchange")) and int(ord_info.get("tp_order_count", 0)) >= 1
        tr = db_open_map.get(sym)

        side = str(pos["side"]).lower()
        qty = float(pos["qty"])
        entry = float(pos["entry_price"])
        mark = float(pos["mark_price"] or entry)
        lev = max(1, int(pos.get("leverage") or (tr.leverage if tr else 2)))
        ccxt_sym = _ccxt_symbol(sym, MARKET_TYPE_FUTURES)
        close_side = "sell" if side == "long" else "buy"

        # Sync existing SL/TP order IDs into DB first
        if tr is not None:
            if has_sl:
                if ord_info.get("stop_order_id"):
                    tr.stop_order_id = str(ord_info["stop_order_id"])
                if ord_info.get("stop_loss"):
                    tr.stop_loss = float(ord_info["stop_loss"])
            if has_tp:
                if ord_info.get("tp_order_id"):
                    tr.tp_order_id = str(ord_info["tp_order_id"])
                if ord_info.get("take_profit"):
                    tr.take_profit = float(ord_info["take_profit"])

        if has_sl and has_tp:
            protected.append(sym)
            continue

        # --- Step A: Ensure exchange STOP-LOSS exists (or close immediately) ---
        sl_ok_now = has_sl
        if not has_sl:
            target_sl = 0.0
            if tr is not None and tr.stop_loss and tr.stop_loss > 0:
                if (side == "long" and tr.stop_loss < entry) or (side == "short" and tr.stop_loss > entry):
                    target_sl = float(tr.stop_loss)
            if target_sl <= 0:
                target_sl = entry * (1.0 - fallback_sl_pct) if side == "long" else entry * (1.0 + fallback_sl_pct)
            target_sl = executor._round_price(ccxt_sym, target_sl)

            price_already_passed_sl = (side == "long" and mark <= target_sl) or (
                side == "short" and mark >= target_sl
            )

            if price_already_passed_sl:
                closed_ok, close_err, exit_px = _close_position_reduce_only_now(
                    ex, ccxt_sym, close_side, qty, fallback_px=mark
                )
                if closed_ok:
                    closed_reduce_only.append(sym)
                    _mark_db_trade_closed(
                        session, tr, exit_px, now, reason="sl_watchdog_price_past_sl_close"
                    )
                    msg = (
                        f"CRITICAL SL WATCHDOG: {sym} ({side}) had NO stop-loss and mark (${mark:.6f}) "
                        f"already passed SL (${target_sl:.6f}). Closed reduce-only @ ${exit_px:.6f}."
                    )
                    record_system_log(session, "CRITICAL", "sl_watchdog", msg)
                    dispatch_alert(session, "CRITICAL", "unprotected_position_closed", msg)
                else:
                    reason = f"Missing SL, mark passed SL (${target_sl:.6f}), AND reduce-only close failed: {close_err}"
                    unprotected.append({"symbol": sym, "side": side, "reason": reason})
                    msg = f"CRITICAL UNPROTECTED POSITION {sym}: {reason}"
                    record_system_log(session, "CRITICAL", "sl_watchdog", msg)
                    dispatch_alert(session, "CRITICAL", "unprotected_position", msg)
                continue

            restore_ok = False
            restore_err = ""
            restored_oid = ""
            try:
                assert_stop_before_liquidation(
                    side,
                    entry,
                    target_sl,
                    lev,
                    max_leverage_limit=AGGRESSIVE_DEMO_MAX_LEVERAGE,
                )
                stop_order = executor._create_conditional_exit_order(
                    ccxt_sym=ccxt_sym,
                    order_type="STOP_MARKET",
                    side=close_side,
                    amount=qty,
                    trigger_price=target_sl,
                )
                restored_oid = str(stop_order.get("id") or "")
                if not restored_oid:
                    raise RuntimeError("Exchange returned empty stop order id on SL restore.")
                restore_ok = True
            except Exception as exc:
                restore_err = redact_text(str(exc))

            if restore_ok:
                restored.append(sym)
                sl_ok_now = True
                if tr is not None:
                    tr.stop_order_id = restored_oid
                    tr.stop_loss = target_sl
                msg = (
                    f"SL WATCHDOG RESTORED: {sym} ({side}) lacked an exchange SL; restored once "
                    f"(order={restored_oid}, stopPrice=${target_sl:.6f})."
                )
                record_system_log(session, "WARNING", "sl_watchdog", msg)
                dispatch_alert(session, "WARNING", "stop_loss_restored", msg)
            else:
                closed_ok, close_err, exit_px = _close_position_reduce_only_now(
                    ex, ccxt_sym, close_side, qty, fallback_px=mark
                )
                if closed_ok:
                    closed_reduce_only.append(sym)
                    _mark_db_trade_closed(
                        session, tr, exit_px, now, reason="sl_watchdog_restore_failed_close"
                    )
                    msg = (
                        f"CRITICAL SL WATCHDOG: {sym} ({side}) SL restore failed ({restore_err}); "
                        f"position immediately closed reduce-only @ ${exit_px:.6f}."
                    )
                    record_system_log(session, "CRITICAL", "sl_watchdog", msg)
                    dispatch_alert(session, "CRITICAL", "unprotected_position_closed", msg)
                else:
                    reason = f"SL restore failed ({restore_err}) AND reduce-only close failed ({close_err})"
                    unprotected.append({"symbol": sym, "side": side, "reason": reason})
                    msg = f"CRITICAL UNPROTECTED POSITION {sym}: {reason}"
                    record_system_log(session, "CRITICAL", "sl_watchdog", msg)
                    dispatch_alert(session, "CRITICAL", "unprotected_position", msg)
                continue

        # --- Step B: Ensure exchange TAKE-PROFIT exists (Phase 3: every position has SL & TP, or closes at once) ---
        if sl_ok_now and not has_tp:
            sl_ref = float(tr.stop_loss) if (tr is not None and tr.stop_loss and tr.stop_loss > 0) else (
                entry * (1.0 - fallback_sl_pct) if side == "long" else entry * (1.0 + fallback_sl_pct)
            )
            sl_dist = max(abs(entry - sl_ref), entry * fallback_sl_pct)
            target_tp = 0.0
            if tr is not None and tr.take_profit and tr.take_profit > 0:
                if (side == "long" and tr.take_profit > entry) or (side == "short" and tr.take_profit < entry):
                    target_tp = float(tr.take_profit)
            if target_tp <= 0:
                target_tp = entry + sl_dist * 2.0 if side == "long" else max(entry * 0.1, entry - sl_dist * 2.0)
            target_tp = executor._round_price(ccxt_sym, target_tp)

            price_already_passed_tp = (side == "long" and mark >= target_tp) or (
                side == "short" and mark <= target_tp
            )
            if price_already_passed_tp:
                closed_ok, close_err, exit_px = _close_position_reduce_only_now(
                    ex, ccxt_sym, close_side, qty, fallback_px=mark
                )
                if closed_ok:
                    closed_reduce_only.append(sym)
                    _mark_db_trade_closed(
                        session, tr, exit_px, now, reason="tp_watchdog_price_past_tp_close"
                    )
                    msg = (
                        f"TP WATCHDOG CLOSED: {sym} ({side}) lacked TP and mark (${mark:.6f}) "
                        f"already reached target (${target_tp:.6f}); closed reduce-only @ ${exit_px:.6f}."
                    )
                    record_system_log(session, "WARNING", "sl_watchdog", msg)
                    dispatch_alert(session, "WARNING", "tp_target_closed", msg)
                else:
                    reason = f"Missing TP, mark passed TP (${target_tp:.6f}), AND reduce-only close failed: {close_err}"
                    unprotected.append({"symbol": sym, "side": side, "reason": reason})
                    dispatch_alert(session, "CRITICAL", "unprotected_position", f"CRITICAL {sym}: {reason}")
                continue

            tp_restore_ok = False
            tp_restore_err = ""
            tp_restored_oid = ""
            try:
                tp_order = executor._create_conditional_exit_order(
                    ccxt_sym=ccxt_sym,
                    order_type="TAKE_PROFIT_MARKET",
                    side=close_side,
                    amount=qty,
                    trigger_price=target_tp,
                )
                tp_restored_oid = str(tp_order.get("id") or "")
                if not tp_restored_oid:
                    raise RuntimeError("Exchange returned empty TP order id on TP restore.")
                tp_restore_ok = True
            except Exception as exc:
                tp_restore_err = redact_text(str(exc))

            if tp_restore_ok:
                if sym not in restored:
                    restored.append(sym)
                protected.append(sym)
                if tr is not None:
                    tr.tp_order_id = tp_restored_oid
                    tr.take_profit = target_tp
                msg = (
                    f"TP WATCHDOG RESTORED: {sym} ({side}) lacked an exchange TP; restored once "
                    f"(order={tp_restored_oid}, triggerPrice=${target_tp:.6f})."
                )
                record_system_log(session, "WARNING", "sl_watchdog", msg)
                dispatch_alert(session, "WARNING", "take_profit_restored", msg)
            else:
                closed_ok, close_err, exit_px = _close_position_reduce_only_now(
                    ex, ccxt_sym, close_side, qty, fallback_px=mark
                )
                if closed_ok:
                    closed_reduce_only.append(sym)
                    _mark_db_trade_closed(
                        session, tr, exit_px, now, reason="tp_watchdog_restore_failed_close"
                    )
                    msg = (
                        f"CRITICAL TP WATCHDOG: {sym} ({side}) TP restore failed ({tp_restore_err}); "
                        f"position immediately closed reduce-only @ ${exit_px:.6f}."
                    )
                    record_system_log(session, "CRITICAL", "sl_watchdog", msg)
                    dispatch_alert(session, "CRITICAL", "unprotected_position_closed", msg)
                else:
                    reason = f"TP restore failed ({tp_restore_err}) AND reduce-only close failed ({close_err})"
                    unprotected.append({"symbol": sym, "side": side, "reason": reason})
                    record_system_log(session, "CRITICAL", "sl_watchdog", f"CRITICAL {sym}: {reason}")
                    dispatch_alert(session, "CRITICAL", "unprotected_position", f"CRITICAL {sym}: {reason}")
        elif sl_ok_now:
            protected.append(sym)

    session.commit()

    rep = {
        "checked": True,
        "checked_at_utc": now.isoformat(),
        "open_positions": len(pos_map),
        "protected_symbols": protected,
        "restored_symbols": restored,
        "closed_reduce_only_symbols": closed_reduce_only,
        "unprotected_positions": unprotected,
        "all_protected": len(unprotected) == 0,
    }
    set_last_sl_watchdog_report(rep)
    return rep


def _close_position_reduce_only_now(
    ex: Any, ccxt_sym: str, close_side: str, qty: float, fallback_px: float
) -> tuple[bool, str, float]:
    """Submit reduceOnly market close FIRST; cancel leftover standard+Algo orders ONLY AFTER close succeeds."""
    try:
        res = ex.create_order(
            symbol=ccxt_sym,
            type="market",
            side=close_side,
            amount=qty,
            params={"reduceOnly": True},
        )
        px = float((res or {}).get("average") or (res or {}).get("price") or fallback_px)
        norm_sym = normalize_exchange_symbol(ccxt_sym)
        try:
            cancel_all_symbol_exit_orders(ex, ccxt_sym, norm_sym)
        except Exception:
            pass
        return True, "", px
    except Exception as exc:
        return False, redact_text(str(exc)), fallback_px


def _mark_db_trade_closed(
    session: Session, tr: Trade | None, exit_px: float, now: datetime, reason: str
) -> None:
    if tr is None:
        return
    entry_px = float(tr.entry_price or 0.0)
    qty_v = float(tr.qty or 0.0)
    gross = (exit_px - entry_px) * qty_v if tr.side == "long" else (entry_px - exit_px) * qty_v
    net = gross - float(tr.fee or 0.0) - float(tr.funding_paid or 0.0)
    notional = entry_px * qty_v
    tr.exit_price = exit_px
    tr.pnl = round(net, 6)
    tr.pnl_pct = round(net / notional, 6) if notional > 0 else 0.0
    tr.status = "closed"
    tr.reason = reason
    tr.closed_at = now
