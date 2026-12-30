"""Bar-by-bar backtester with fees, spread, slippage, 8h funding rates, and isolated liquidation.

Strict causality:
- Signals at bar t close execute at bar t+1 open.
- Stop-loss uses ATR/price from bar t (never bar t+1).
- Gap-through stops and isolated-margin liquidations are modeled conservatively.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import math

import numpy as np
import pandas as pd

from app.safety import (
    FUTURES_REQUIRED_MARGIN_MODE,
    FUTURES_REQUIRED_POSITION_MODE,
    MARKET_TYPE_FUTURES,
    MARKET_TYPE_SPOT,
    MAX_DAILY_LOSS_PCT,
    MAX_RISK_PER_TRADE_PCT,
    SPOT_REQUIRED_LEVERAGE,
    SPOT_REQUIRED_MARGIN_MODE,
    SafetyViolationError,
    assert_market_config,
    assert_stop_before_liquidation,
    estimate_isolated_liquidation_price,
)


def bars_per_year_for_timeframe(timeframe: str) -> int:
    tf = timeframe.strip().lower()
    mapping = {"15m": 96 * 365, "30m": 48 * 365, "1h": 24 * 365, "4h": 6 * 365, "1d": 365}
    return mapping.get(tf, 24 * 365)


@dataclass(frozen=True)
class BacktestConfig:
    symbol: str = "BTCUSDT"
    market_type: str = MARKET_TYPE_FUTURES
    timeframe: str = "1h"
    leverage: int = 2
    margin_mode: str = FUTURES_REQUIRED_MARGIN_MODE
    position_mode: str = FUTURES_REQUIRED_POSITION_MODE
    initial_equity: float = 10_000.0
    risk_per_trade_pct: float = MAX_RISK_PER_TRADE_PCT
    daily_loss_limit_pct: float = MAX_DAILY_LOSS_PCT
    fee_rate: float = 0.0005  # 5 bps taker per side
    spread_bps: float = 2.0  # 2 bps full bid-ask spread (1 bp half-spread per side)
    slippage_bps: float = 3.0  # 3 bps adverse execution slippage per side
    sl_atr_mult: float = 2.0  # Stop-loss = 2x ATR(14) from prior closed bar
    fallback_sl_pct: float = 0.02  # 2% stop fallback when ATR unavailable
    maintenance_margin_rate: float = 0.004  # 0.4% Binance USDT-M tier 1 MMR
    default_funding_rate_8h: float = 0.0001  # 1 bp per 8h fallback if funding_df omitted
    bars_per_year: int | None = None

    def __post_init__(self) -> None:
        if self.bars_per_year is None:
            object.__setattr__(self, "bars_per_year", bars_per_year_for_timeframe(self.timeframe))
        assert_market_config(
            market_type=self.market_type,
            leverage=self.leverage,
            margin_mode=self.margin_mode,
            position_mode=self.position_mode,
        )
        if self.initial_equity <= 0:
            raise ValueError("initial_equity must be positive")
        if not (0.0 < self.risk_per_trade_pct <= MAX_RISK_PER_TRADE_PCT):
            raise SafetyViolationError(
                f"risk_per_trade_pct={self.risk_per_trade_pct} exceeds hard cap {MAX_RISK_PER_TRADE_PCT}"
            )
        if not (0.0 < self.daily_loss_limit_pct <= MAX_DAILY_LOSS_PCT):
            raise SafetyViolationError(
                f"daily_loss_limit_pct={self.daily_loss_limit_pct} exceeds hard cap {MAX_DAILY_LOSS_PCT}"
            )


@dataclass
class SimulatedTrade:
    side: str
    qty: float
    entry_time: datetime
    entry_price: float
    stop_loss: float
    liquidation_price: float | None
    exit_time: datetime
    exit_price: float
    fee: float
    slippage: float
    funding_paid: float
    pnl: float
    pnl_pct: float
    exit_reason: str
    liquidated: bool = False


@dataclass
class BacktestResult:
    config: BacktestConfig
    initial_equity: float
    final_equity: float
    total_return_pct: float
    annualized_sharpe: float
    annualized_sortino: float
    max_drawdown_pct: float
    total_trades: int
    win_rate: float
    profit_factor: float
    avg_trade_pnl: float
    total_fees: float
    total_slippage: float
    total_funding_paid: float
    liquidations: int
    trades: list[SimulatedTrade] = field(default_factory=list)
    equity_curve: list[dict[str, object]] = field(default_factory=list)

    def summary_dict(self) -> dict[str, object]:
        return {
            "symbol": self.config.symbol,
            "market_type": self.config.market_type,
            "leverage": self.config.leverage,
            "initial_equity": round(self.initial_equity, 4),
            "final_equity": round(self.final_equity, 4),
            "total_return_pct": round(self.total_return_pct, 6),
            "annualized_sharpe": round(self.annualized_sharpe, 4),
            "annualized_sortino": round(self.annualized_sortino, 4),
            "max_drawdown_pct": round(self.max_drawdown_pct, 6),
            "total_trades": self.total_trades,
            "win_rate": round(self.win_rate, 4),
            "profit_factor": round(self.profit_factor, 4)
            if math.isfinite(self.profit_factor)
            else None,
            "avg_trade_pnl": round(self.avg_trade_pnl, 4),
            "total_fees": round(self.total_fees, 4),
            "total_slippage": round(self.total_slippage, 4),
            "total_funding_paid": round(self.total_funding_paid, 4),
            "liquidations": self.liquidations,
        }


def _apply_execution_cost(raw_price: float, is_buy: bool, cfg: BacktestConfig) -> tuple[float, float]:
    """Return (filled_price, per_unit_slippage_and_spread_cost)."""
    adverse_frac = (cfg.spread_bps / 20_000.0) + (cfg.slippage_bps / 10_000.0)
    if is_buy:
        filled = raw_price * (1.0 + adverse_frac)
        return filled, filled - raw_price
    filled = raw_price * (1.0 - adverse_frac)
    return filled, raw_price - filled


def _funding_events_in_bar(
    open_time: pd.Timestamp,
    close_time: pd.Timestamp,
    funding_lookup: dict[pd.Timestamp, float] | None,
    default_rate: float,
) -> list[float]:
    """Return funding rate(s) occurring in [open_time, close_time) for USDT-M perpetuals."""
    rates: list[float] = []
    if funding_lookup is not None:
        for ft, rate in funding_lookup.items():
            if open_time <= ft < close_time:
                rates.append(rate)
        return rates

    # Standard Binance 8h UTC funding schedule: 00:00, 08:00, 16:00 UTC.
    cur = open_time.floor("8h")
    while cur < close_time:
        if cur >= open_time and cur.hour in (0, 8, 16) and cur.minute == 0:
            rates.append(default_rate)
        cur = cur + pd.Timedelta(hours=8)
    return rates


def run_backtest(
    df: pd.DataFrame,
    signals: pd.Series | np.ndarray | list[int],
    config: BacktestConfig | None = None,
    funding_df: pd.DataFrame | None = None,
    use_fixed_full_allocation: bool = False,
) -> BacktestResult:
    """Run strictly causal bar-by-bar backtest.

    `signals[t]` in {-1, 0, 1} is decided at bar `t` close and executed at bar `t+1` open.
    `use_fixed_full_allocation=True` is reserved for Buy-and-Hold benchmark comparison.
    """
    cfg = config or BacktestConfig()
    if len(df) < 2:
        raise ValueError("Backtest requires at least 2 bars.")

    data = df.reset_index(drop=True).copy()
    sig = pd.Series(signals).reset_index(drop=True).astype(int)
    if len(sig) != len(data):
        raise ValueError(f"Signal length ({len(sig)}) must match DataFrame length ({len(data)}).")

    if "open_time" in data.columns:
        open_times = pd.to_datetime(data["open_time"], utc=True)
    else:
        open_times = pd.date_range("2026-01-01", periods=len(data), freq="1h", tz="UTC")
    if "close_time" in data.columns:
        close_times = pd.to_datetime(data["close_time"], utc=True)
    else:
        close_times = open_times + pd.Timedelta(hours=1)

    funding_lookup: dict[pd.Timestamp, float] | None = None
    if funding_df is not None and len(funding_df) > 0:
        ft_col = pd.to_datetime(funding_df["funding_time"], utc=True)
        funding_lookup = {
            ts: float(rate) for ts, rate in zip(ft_col, funding_df["funding_rate"])
        }

    equity = float(cfg.initial_equity)
    peak_equity = equity
    day_start_equity = equity
    current_utc_day = open_times.iloc[0].date()
    daily_halted = False

    # Active position state
    pos_side: str | None = None  # "long" or "short"
    pos_qty: float = 0.0
    pos_entry_price: float = 0.0
    pos_entry_time: datetime | None = None
    pos_stop_loss: float = 0.0
    pos_liq_price: float | None = None
    pos_isolated_margin: float = 0.0
    pos_entry_fee: float = 0.0
    pos_entry_slippage: float = 0.0
    pos_funding_paid: float = 0.0

    trades: list[SimulatedTrade] = []
    equity_curve: list[dict[str, object]] = []

    def _close_position(
        exit_time: datetime,
        raw_exit_price: float,
        reason: str,
        liquidated: bool = False,
    ) -> None:
        nonlocal equity, pos_side, pos_qty, pos_entry_price, pos_entry_time
        nonlocal pos_stop_loss, pos_liq_price, pos_isolated_margin
        nonlocal pos_entry_fee, pos_entry_slippage, pos_funding_paid

        assert pos_side is not None and pos_entry_time is not None
        is_long = pos_side == "long"

        if liquidated:
            # Isolated margin liquidation: max loss is the allocated isolated margin + entry fee.
            exit_price = raw_exit_price
            exit_slippage = 0.0
            exit_fee = pos_qty * exit_price * cfg.fee_rate
            gross_pnl = -pos_isolated_margin
            net_pnl = gross_pnl - pos_entry_fee - pos_funding_paid
        else:
            exit_price, unit_slip = _apply_execution_cost(
                raw_exit_price, is_buy=(not is_long), cfg=cfg
            )
            exit_slippage = unit_slip * pos_qty
            exit_fee = pos_qty * exit_price * cfg.fee_rate
            if is_long:
                gross_pnl = (exit_price - pos_entry_price) * pos_qty
            else:
                gross_pnl = (pos_entry_price - exit_price) * pos_qty
            net_pnl = gross_pnl - pos_entry_fee - exit_fee - pos_funding_paid
            # Isolated margin floor: cannot lose more than allocated margin on leveraged position.
            if cfg.market_type != MARKET_TYPE_SPOT and net_pnl < -(pos_isolated_margin + pos_entry_fee):
                net_pnl = -(pos_isolated_margin + pos_entry_fee)
                liquidated = True
                reason = "liquidation_gap"

        equity_before = equity
        equity = max(0.0, equity + net_pnl)
        trades.append(
            SimulatedTrade(
                side=pos_side,
                qty=pos_qty,
                entry_time=pos_entry_time,
                entry_price=pos_entry_price,
                stop_loss=pos_stop_loss,
                liquidation_price=pos_liq_price,
                exit_time=exit_time,
                exit_price=exit_price,
                fee=pos_entry_fee + exit_fee,
                slippage=pos_entry_slippage + exit_slippage,
                funding_paid=pos_funding_paid,
                pnl=net_pnl,
                pnl_pct=(net_pnl / equity_before) if equity_before > 0 else 0.0,
                exit_reason=reason,
                liquidated=liquidated,
            )
        )

        pos_side = None
        pos_qty = 0.0
        pos_entry_price = 0.0
        pos_entry_time = None
        pos_stop_loss = 0.0
        pos_liq_price = None
        pos_isolated_margin = 0.0
        pos_entry_fee = 0.0
        pos_entry_slippage = 0.0
        pos_funding_paid = 0.0

    for i in range(len(data)):
        bar = data.iloc[i]
        t_open = open_times.iloc[i]
        t_close = close_times.iloc[i]
        o = float(bar["open"])
        h = float(bar["high"])
        l = float(bar["low"])
        c = float(bar["close"])

        # Reset daily loss tracker at UTC midnight boundary.
        bar_day = t_open.date()
        if bar_day != current_utc_day:
            current_utc_day = bar_day
            # Mark-to-market equity at day rollover
            unrealized = 0.0
            if pos_side == "long":
                unrealized = (o - pos_entry_price) * pos_qty
            elif pos_side == "short":
                unrealized = (pos_entry_price - o) * pos_qty
            day_start_equity = max(0.0, equity + unrealized)
            daily_halted = False

        # 1. Execute signal decided on PREVIOUS closed bar (i - 1) at THIS bar's OPEN (i).
        if i > 0 and equity > 0:
            prev_sig = int(sig.iloc[i - 1])
            # Spot is strictly long-only: -1 means flat, never short.
            if cfg.market_type == MARKET_TYPE_SPOT and prev_sig < 0:
                prev_sig = 0

            desired_side: str | None = (
                "long" if prev_sig > 0 else ("short" if prev_sig < 0 else None)
            )

            # Close if signal flipped or went flat.
            if pos_side is not None and desired_side != pos_side:
                _close_position(t_open.to_pydatetime(), o, reason="signal_exit")

            # Check daily loss limit before opening a new trade.
            if day_start_equity > 0 and (equity - day_start_equity) / day_start_equity <= -cfg.daily_loss_limit_pct:
                daily_halted = True

            # Open new position if flat, signal active, and not daily-halted.
            if pos_side is None and desired_side is not None and not daily_halted and equity > 0:
                is_long = desired_side == "long"
                fill_price, unit_slip = _apply_execution_cost(o, is_buy=is_long, cfg=cfg)

                # Stop-loss distance from PRIOR bar's ATR (strictly causal).
                prev_atr = float(data.iloc[i - 1]["atr_14"]) if "atr_14" in data.columns and pd.notna(data.iloc[i - 1]["atr_14"]) else float("nan")
                if math.isfinite(prev_atr) and prev_atr > 0:
                    sl_dist = prev_atr * cfg.sl_atr_mult
                else:
                    sl_dist = fill_price * cfg.fallback_sl_pct

                # Ensure stop distance stays strictly well before liquidation on leveraged markets.
                liq_price: float | None = None
                if cfg.market_type != MARKET_TYPE_SPOT:
                    liq_price = estimate_isolated_liquidation_price(
                        desired_side, fill_price, cfg.leverage, cfg.maintenance_margin_rate
                    )
                    max_safe_dist = abs(fill_price - liq_price) * 0.45
                    sl_dist = min(sl_dist, max_safe_dist)

                stop_loss = fill_price - sl_dist if is_long else fill_price + sl_dist
                if cfg.market_type != MARKET_TYPE_SPOT:
                    assert_stop_before_liquidation(
                        desired_side, fill_price, stop_loss, cfg.leverage, cfg.maintenance_margin_rate
                    )

                if use_fixed_full_allocation:
                    # Used strictly for Buy-and-Hold baseline comparison (1x unleveraged cash equity).
                    qty = (equity / (1.0 + cfg.fee_rate)) / fill_price
                    stop_loss = 0.0
                    liq_price = None
                else:
                    # 1% risk per trade — leverage MUST NOT increase risk!
                    risk_dollars = equity * cfg.risk_per_trade_pct
                    qty_by_risk = risk_dollars / max(abs(fill_price - stop_loss), 1e-12)
                    # Cap notional by isolated margin buying power (equity * leverage * 0.99).
                    max_notional = (equity * cfg.leverage * 0.99) / (1.0 + cfg.fee_rate * cfg.leverage)
                    qty = min(qty_by_risk, max_notional / fill_price)

                if qty > 0:
                    pos_side = desired_side
                    pos_qty = qty
                    pos_entry_price = fill_price
                    pos_entry_time = t_open.to_pydatetime()
                    pos_stop_loss = stop_loss
                    pos_liq_price = liq_price
                    pos_isolated_margin = (qty * fill_price) / cfg.leverage
                    pos_entry_fee = qty * fill_price * cfg.fee_rate
                    pos_entry_slippage = unit_slip * qty
                    pos_funding_paid = 0.0

        # 2. Apply perpetual funding rates if holding a futures position across funding window.
        if pos_side is not None and cfg.market_type == MARKET_TYPE_FUTURES:
            f_rates = _funding_events_in_bar(
                t_open, t_close, funding_lookup, cfg.default_funding_rate_8h
            )
            for fr in f_rates:
                # Positive funding rate: longs pay, shorts receive.
                sign = 1.0 if pos_side == "long" else -1.0
                funding_cost = sign * pos_qty * c * fr
                pos_funding_paid += funding_cost

        # 3. Intra-bar liquidation & stop-loss checks (conservative ordering).
        if pos_side is not None and not use_fixed_full_allocation:
            is_long = pos_side == "long"
            # Check gap liquidation or isolated liquidation breach first.
            if pos_liq_price is not None:
                liq_hit = (l <= pos_liq_price) if is_long else (h >= pos_liq_price)
                gap_past_liq = (o <= pos_liq_price) if is_long else (o >= pos_liq_price)
                if gap_past_liq:
                    _close_position(t_open.to_pydatetime(), o, reason="liquidation", liquidated=True)
                elif pos_stop_loss > 0:
                    sl_hit = (l <= pos_stop_loss) if is_long else (h >= pos_stop_loss)
                    if sl_hit:
                        # Conservative fill: if bar opens past SL, fill at open; else at SL.
                        trigger_price = min(o, pos_stop_loss) if is_long else max(o, pos_stop_loss)
                        _close_position(t_close.to_pydatetime(), trigger_price, reason="stop_loss")
                    elif liq_hit:
                        _close_position(
                            t_close.to_pydatetime(), pos_liq_price, reason="liquidation", liquidated=True
                        )
                elif liq_hit:
                    _close_position(
                        t_close.to_pydatetime(), pos_liq_price, reason="liquidation", liquidated=True
                    )
            elif pos_stop_loss > 0:
                sl_hit = (l <= pos_stop_loss) if is_long else (h >= pos_stop_loss)
                if sl_hit:
                    trigger_price = min(o, pos_stop_loss) if is_long else max(o, pos_stop_loss)
                    _close_position(t_close.to_pydatetime(), trigger_price, reason="stop_loss")

        # 4. Mark-to-market equity & daily loss limit breach check at bar close.
        unrealized = 0.0
        if pos_side == "long":
            unrealized = (c - pos_entry_price) * pos_qty - pos_entry_fee - pos_funding_paid
        elif pos_side == "short":
            unrealized = (pos_entry_price - c) * pos_qty - pos_entry_fee - pos_funding_paid

        mtm_equity = max(0.0, equity + unrealized)
        if day_start_equity > 0 and (mtm_equity - day_start_equity) / day_start_equity <= -cfg.daily_loss_limit_pct:
            daily_halted = True
            if pos_side is not None and not use_fixed_full_allocation:
                _close_position(t_close.to_pydatetime(), c, reason="daily_loss_limit")
                mtm_equity = equity

        peak_equity = max(peak_equity, mtm_equity)
        dd_pct = ((peak_equity - mtm_equity) / peak_equity) if peak_equity > 0 else 0.0
        equity_curve.append(
            {
                "timestamp": t_close.isoformat(),
                "equity": round(mtm_equity, 4),
                "drawdown_pct": round(dd_pct, 6),
            }
        )

    # Close any open position at the final bar close so PnL is fully realized.
    if pos_side is not None:
        _close_position(close_times.iloc[-1].to_pydatetime(), float(data.iloc[-1]["close"]), reason="end_of_backtest")
        peak_equity = max(peak_equity, equity)
        dd_pct = ((peak_equity - equity) / peak_equity) if peak_equity > 0 else 0.0
        equity_curve[-1]["equity"] = round(equity, 4)
        equity_curve[-1]["drawdown_pct"] = round(dd_pct, 6)

    # Compute performance metrics from equity curve & trades.
    eq_series = pd.Series([p["equity"] for p in equity_curve], dtype=float)
    bar_returns = eq_series.pct_change().dropna()
    bar_returns = bar_returns[np.isfinite(bar_returns)]

    if len(bar_returns) > 1 and bar_returns.std(ddof=0) > 0:
        sharpe = float((bar_returns.mean() / bar_returns.std(ddof=0)) * math.sqrt(cfg.bars_per_year))
    else:
        sharpe = 0.0

    downside = bar_returns[bar_returns < 0]
    if len(downside) > 1 and downside.std(ddof=0) > 0:
        sortino = float((bar_returns.mean() / downside.std(ddof=0)) * math.sqrt(cfg.bars_per_year))
    else:
        sortino = 0.0

    max_dd = max((float(p["drawdown_pct"]) for p in equity_curve), default=0.0)
    total_return_pct = (equity - cfg.initial_equity) / cfg.initial_equity

    wins = [t.pnl for t in trades if t.pnl > 0]
    losses = [-t.pnl for t in trades if t.pnl < 0]
    win_rate = (len(wins) / len(trades)) if trades else 0.0
    if losses:
        profit_factor = sum(wins) / sum(losses)
    elif wins:
        profit_factor = float("inf")
    else:
        profit_factor = 0.0

    return BacktestResult(
        config=cfg,
        initial_equity=cfg.initial_equity,
        final_equity=equity,
        total_return_pct=total_return_pct,
        annualized_sharpe=sharpe,
        annualized_sortino=sortino,
        max_drawdown_pct=max_dd,
        total_trades=len(trades),
        win_rate=win_rate,
        profit_factor=profit_factor,
        avg_trade_pnl=(sum(t.pnl for t in trades) / len(trades)) if trades else 0.0,
        total_fees=sum(t.fee for t in trades),
        total_slippage=sum(t.slippage for t in trades),
        total_funding_paid=sum(t.funding_paid for t in trades),
        liquidations=sum(1 for t in trades if t.liquidated),
        trades=trades,
        equity_curve=equity_curve,
    )
