"""Phase 6: Early Exit Engine ('cancel trade if suspicious').

Evaluates open positions against 6 defensive triggers:
1. strong_opposite_signal
2. safety_filter_pause_or_coin_hack
3. abnormal_volume_or_price_spike
4. spread_or_funding_jump
5. max_holding_time_reached
6. stale_data

Safety invariants:
- Modes: 'off' | 'alert_only' (default) | 'auto'.
- Reduce-only close order ONLY; NEVER cancels exchange SL before position is completely flat.
- NEVER widens stop-loss; handles partial fills & API errors cleanly without leaving unguarded exposure.
- Includes honest cost-inclusive backtest comparison: WITH early exit vs WITHOUT early exit.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy.orm import Session

from app.backtest.engine import BacktestConfig, run_backtest
from app.db.models import Trade
from app.execution.binance_demo import (
    _ccxt_symbol,
    cancel_all_symbol_exit_orders,
    resolve_actual_order_fill,
    verify_exchange_demo_urls,
)
from app.observability.alerts import dispatch_alert
from app.observability.logging import record_system_log, redact_text
from app.safety import MARKET_TYPE_FUTURES, SafetyViolationError

EARLY_EXIT_MODES: frozenset[str] = frozenset({"off", "alert_only", "auto"})


@dataclass(frozen=True)
class EarlyExitContext:
    now_utc: datetime
    mark_price: float
    opposite_signal_confidence: float = 0.0  # 0..1 confidence of strong opposite signal
    safety_decision: str = "TRADE"  # TRADE | REDUCE | PAUSE
    paused_symbols: tuple[str, ...] = ()
    volume_zscore: float = 0.0
    adverse_bar_return_pct: float = 0.0  # positive = adverse move against position
    atr_pct: float = 0.015
    spread_bps: float = 2.0
    funding_rate_8h: float = 0.0  # signed funding rate (positive hurts longs, negative hurts shorts)
    data_age_minutes: float = 0.0


@dataclass(frozen=True)
class EarlyExitAssessment:
    should_exit: bool
    triggers: list[str] = field(default_factory=list)
    primary_trigger: str | None = None
    reason: str = ""


def evaluate_early_exit_triggers(
    trade: Trade,
    ctx: EarlyExitContext,
    opposite_conf_threshold: float = 0.72,
    vol_z_threshold: float = 4.0,
    spike_atr_mult: float = 3.0,
    spread_bps_threshold: float = 35.0,
    adverse_funding_threshold: float = 0.0010,
    stale_minutes_threshold: float = 120.0,
) -> EarlyExitAssessment:
    """Evaluate all 6 early-exit triggers deterministically on an open position."""
    triggers: list[str] = []
    reasons: list[str] = []

    sym = trade.symbol.upper().strip()
    side = trade.side.lower().strip()

    # 1. Strong opposite signal
    if ctx.opposite_signal_confidence >= opposite_conf_threshold:
        triggers.append("strong_opposite_signal")
        reasons.append(f"strong opposite signal ({ctx.opposite_signal_confidence:.0%} >= {opposite_conf_threshold:.0%})")

    # 2. Safety filter PAUSE or coin-specific hack
    if ctx.safety_decision.upper() == "PAUSE":
        triggers.append("safety_filter_pause")
        reasons.append("Market Safety Filter = PAUSE")
    elif sym in {s.upper() for s in ctx.paused_symbols}:
        triggers.append("coin_specific_hack")
        reasons.append(f"coin-specific hack pause active on {sym}")

    # 3. Abnormal volume or adverse price spike
    if ctx.volume_zscore >= vol_z_threshold:
        triggers.append("abnormal_volume_spike")
        reasons.append(f"abnormal volume spike (z={ctx.volume_zscore:.1f} >= {vol_z_threshold:.1f})")
    if ctx.atr_pct > 0 and ctx.adverse_bar_return_pct >= spike_atr_mult * ctx.atr_pct:
        triggers.append("abnormal_price_spike")
        reasons.append(
            f"adverse price spike ({ctx.adverse_bar_return_pct:.2%} >= {spike_atr_mult:.1f}x ATR)"
        )

    # 4. Spread or adverse funding jump
    if ctx.spread_bps >= spread_bps_threshold:
        triggers.append("spread_jump")
        reasons.append(f"spread widened to {ctx.spread_bps:.1f} bps (>= {spread_bps_threshold:.0f} bps)")
    adverse_funding = ctx.funding_rate_8h if side == "long" else -ctx.funding_rate_8h
    if adverse_funding >= adverse_funding_threshold:
        triggers.append("funding_jump")
        reasons.append(
            f"adverse 8h funding jump ({adverse_funding * 100:.3f}% >= {adverse_funding_threshold * 100:.3f}%)"
        )

    # 5. Max holding time reached
    if trade.max_hold_until is not None:
        mhu = (
            trade.max_hold_until.replace(tzinfo=timezone.utc)
            if trade.max_hold_until.tzinfo is None
            else trade.max_hold_until.astimezone(timezone.utc)
        )
        now_u = (
            ctx.now_utc.replace(tzinfo=timezone.utc)
            if ctx.now_utc.tzinfo is None
            else ctx.now_utc.astimezone(timezone.utc)
        )
        if now_u >= mhu:
            triggers.append("max_holding_time")
            reasons.append("maximum holding time reached")

    # 6. Stale market data
    if ctx.data_age_minutes > stale_minutes_threshold:
        triggers.append("stale_data")
        reasons.append(f"market data stale ({ctx.data_age_minutes:.0f}m > {stale_minutes_threshold:.0f}m)")

    if not triggers:
        return EarlyExitAssessment(should_exit=False)

    return EarlyExitAssessment(
        should_exit=True,
        triggers=triggers,
        primary_trigger=triggers[0],
        reason="; ".join(reasons),
    )


def execute_early_exit(
    session: Session,
    trade: Trade,
    assessment: EarlyExitAssessment,
    mode: str = "alert_only",
    exchange: Any | None = None,
    mark_price: float | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Handle a triggered early exit respecting mode ('off' | 'alert_only' | 'auto'),
    reduce-only orders, partial fills, SL preservation on failure, and TP/SL cleanup."""
    mode_l = (mode or "alert_only").strip().lower()
    if mode_l not in EARLY_EXIT_MODES:
        raise SafetyViolationError(f"Invalid early_exit_mode={mode!r}; allowed: {sorted(EARLY_EXIT_MODES)}")

    now = now_utc or datetime.now(timezone.utc)
    if mode_l == "off" or not assessment.should_exit:
        return {"action": "none", "trade_id": trade.id, "mode": mode_l}

    reason_code = f"early_exit_{assessment.primary_trigger or 'suspicious'}"
    log_msg = f"Early exit ({mode_l}) on {trade.symbol} trade #{trade.id}: {assessment.reason}"

    if mode_l == "alert_only":
        record_system_log(session, "WARNING", "early_exit", log_msg)
        dispatch_alert(session, "WARNING", "early_exit_alert", log_msg)
        session.commit()
        return {
            "action": "alert_only",
            "trade_id": trade.id,
            "symbol": trade.symbol,
            "triggers": assessment.triggers,
            "reason": assessment.reason,
        }

    # Auto mode: submit reduce-only close order FIRST; NEVER cancel SL until position is flat!
    orig_qty = float(trade.qty)
    close_side = "sell" if trade.side == "long" else "buy"
    exit_px: float | None = float(mark_price or trade.entry_price) if exchange is None else None
    filled_qty = orig_qty
    order_fee = 0.0

    if exchange is not None:
        verify_exchange_demo_urls(exchange)
        ccxt_sym = _ccxt_symbol(trade.symbol, trade.market_type)
        try:
            params = {"reduceOnly": True} if trade.market_type == MARKET_TYPE_FUTURES else {}
            order = exchange.create_order(
                symbol=ccxt_sym,
                type="market",
                side=close_side,
                amount=orig_qty,
                params=params,
            )
            actual_px, actual_filled, order_fee = resolve_actual_order_fill(exchange, ccxt_sym, order)
            filled_qty = actual_filled if actual_filled is not None else orig_qty
            exit_px = actual_px  # NEVER substitute mark_price for an exchange fill!
        except Exception as exc:
            # API failure: NEVER cancel SL or mark closed — keep position protected!
            err = redact_text(f"Early exit reduce-only failed for {trade.symbol} #{trade.id} (SL preserved): {exc}")
            record_system_log(session, "ERROR", "early_exit", err)
            dispatch_alert(session, "CRITICAL", "early_exit_error", err)
            session.commit()
            return {
                "action": "failed_sl_preserved",
                "trade_id": trade.id,
                "symbol": trade.symbol,
                "error": err,
                "sl_preserved": True,
            }

        remaining_qty = max(0.0, orig_qty - filled_qty)
        if remaining_qty > 1e-9:
            # Partial fill: reduce tracked qty, KEEP exchange SL active (NEVER cancel SL while open!)
            trade.qty = remaining_qty
            warn = (
                f"Early exit PARTIAL FILL on {trade.symbol} #{trade.id}: "
                f"filled {filled_qty:.6f}/{orig_qty:.6f}, remaining {remaining_qty:.6f} (SL kept active)."
            )
            record_system_log(session, "WARNING", "early_exit", warn)
            dispatch_alert(session, "WARNING", "early_exit_partial", warn)
            session.commit()
            return {
                "action": "partial_fill_sl_preserved",
                "trade_id": trade.id,
                "symbol": trade.symbol,
                "filled_qty": filled_qty,
                "remaining_qty": remaining_qty,
                "sl_preserved": True,
            }

        # Position is now 100% FLAT -> safely cancel leftover SL/TP orders (standard + Algo)
        cancel_all_symbol_exit_orders(exchange, ccxt_sym, trade.symbol.upper().replace("/", ""))

    trade.fee = round(float(trade.fee or 0.0) + order_fee, 6)
    trade.status = "closed"
    trade.reason = reason_code
    trade.closed_at = now
    if exit_px is not None and exit_px > 0:
        raw_pnl = (
            (exit_px - float(trade.entry_price)) * orig_qty
            if trade.side == "long"
            else (float(trade.entry_price) - exit_px) * orig_qty
        )
        net_pnl: float | None = round(raw_pnl - float(trade.fee or 0.0) - float(trade.funding_paid or 0.0), 6)
        notional = float(trade.entry_price) * orig_qty
        trade.exit_price = exit_px
        trade.pnl = net_pnl
        trade.pnl_pct = round(net_pnl / notional, 6) if notional > 0 else 0.0
        trade.accounting_status = "reconciled"
        trade.realized_pnl_source = "exchange_fill" if exchange is not None else "paper_mark"
    else:
        net_pnl = None
        trade.exit_price = None
        trade.pnl = None
        trade.pnl_pct = None
        trade.accounting_status = "pending"
        trade.realized_pnl_source = None
    record_system_log(
        session,
        "INFO",
        "early_exit",
        f"Executed {log_msg} | exit={f'{exit_px:.4f}' if exit_px else 'pending'}, pnl={f'{net_pnl:.4f}' if net_pnl is not None else 'pending'}",
    )
    session.commit()

    return {
        "action": "closed_early_exit",
        "trade_id": trade.id,
        "symbol": trade.symbol,
        "exit_price": exit_px,
        "pnl": round(net_pnl, 4) if net_pnl is not None else None,
        "reason": reason_code,
        "triggers": assessment.triggers,
    }


def compare_backtest_with_and_without_early_exit(
    candles_df: pd.DataFrame,
    signals: pd.Series,
    config: BacktestConfig,
    funding_df: pd.DataFrame | None = None,
    max_hold_bars: int = 24,
    vol_z_spike: float = 4.0,
) -> dict[str, Any]:
    """Backtest the exact same signal series WITH vs WITHOUT early exit (using identical fees,
    slippage, and funding costs) and honestly report which performs better."""
    base_res = run_backtest(candles_df, signals, config=config, funding_df=funding_df)

    # Build early-exit-filtered signal series causally:
    # Forces flat (0) on bar t if open for >= max_hold_bars, volume z-score >= vol_z_spike,
    # or adverse 1-bar move >= 3x rolling ATR.
    work = candles_df.reset_index(drop=True)
    sig_vals = pd.Series(signals).reset_index(drop=True).fillna(0).astype(int).to_numpy().copy()

    vol = work["volume"].astype(float)
    vol_mean = vol.rolling(20, min_periods=10).mean()
    vol_std = vol.rolling(20, min_periods=10).std(ddof=0).replace(0.0, np.nan)
    vol_z = ((vol - vol_mean) / vol_std).fillna(0.0).to_numpy()

    close = work["close"].astype(float)
    ret_1 = close.pct_change().fillna(0.0).to_numpy()
    tr = (work["high"].astype(float) - work["low"].astype(float)) / close.replace(0.0, np.nan)
    atr_pct = tr.rolling(14, min_periods=5).mean().fillna(0.015).to_numpy()

    pos_dir = 0
    bars_held = 0
    early_exit_triggers = 0
    for i in range(len(sig_vals)):
        s = int(sig_vals[i])
        if pos_dir != 0:
            bars_held += 1
            adverse = (-ret_1[i] if pos_dir > 0 else ret_1[i])
            hit_hold = bars_held >= max_hold_bars
            hit_vol = vol_z[i] >= vol_z_spike
            hit_spike = adverse >= 3.0 * atr_pct[i]
            if hit_hold or hit_vol or hit_spike:
                sig_vals[i] = 0
                pos_dir = 0
                bars_held = 0
                early_exit_triggers += 1
                continue
        if s != pos_dir:
            pos_dir = s
            bars_held = 0

    ee_res = run_backtest(
        candles_df, pd.Series(sig_vals, index=candles_df.index), config=config, funding_df=funding_df
    )

    b_sum = base_res.summary_dict()
    e_sum = ee_res.summary_dict()
    b_ret = float(b_sum["total_return_pct"])
    e_ret = float(e_sum["total_return_pct"])
    if e_ret > b_ret + 1e-6:
        winner = "with_early_exit"
    elif b_ret > e_ret + 1e-6:
        winner = "without_early_exit"
    else:
        winner = "tie"

    return {
        "winner": winner,
        "early_exit_triggers_count": early_exit_triggers,
        "return_delta_pct": round(e_ret - b_ret, 6),
        "drawdown_delta_pct": round(
            float(e_sum["max_drawdown_pct"]) - float(b_sum["max_drawdown_pct"]), 6
        ),
        "without_early_exit": b_sum,
        "with_early_exit": e_sum,
    }
