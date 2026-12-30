"""Whole-portfolio walk-forward backtester for multi-coin USDT-M futures scanner vs simple baselines.

Guarantees:
- Point-in-time universe selection (no survivorship bias or future volume peeking).
- Purged chronological walk-forward training (no label overlap into test folds).
- Next-bar open entry with fees, spread, slippage, 8h funding rates, and isolated liquidation.
- Exit by stop-loss (well before liquidation), take-profit, or time limit, then re-scan.
- Max 5 open trades, 1 per coin, <= 1% per trade, <= 3% total open risk, 3% daily loss limit,
  correlation cap, default 2x isolated leverage (hard max 3x).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math

import numpy as np
import pandas as pd

from app.indicators.engine import FEATURE_COLUMNS, compute_indicators
from app.safety import (
    DEFAULT_MAX_CORRELATION,
    FUTURES_DEFAULT_LEVERAGE,
    FUTURES_REQUIRED_MARGIN_MODE,
    FUTURES_REQUIRED_POSITION_MODE,
    MARKET_TYPE_FUTURES,
    MAX_DAILY_LOSS_PCT,
    MAX_OPEN_TRADES,
    MAX_RISK_PER_TRADE_PCT,
    MAX_TOTAL_OPEN_RISK_PCT,
    assert_market_config,
)
from app.scanner.portfolio_risk import OpenPositionSpec, PortfolioRiskEngine
from app.scanner.ranker import (
    RankedCandidate,
    build_pooled_regression_dataset,
    rank_candidates_from_features,
    train_pooled_return_model,
)
from app.scanner.universe import select_point_in_time_universe


@dataclass(frozen=True)
class PortfolioBacktestConfig:
    initial_equity: float = 10_000.0
    leverage: int = FUTURES_DEFAULT_LEVERAGE
    fee_rate: float = 0.0005
    spread_bps: float = 4.0
    slippage_bps: float = 3.0
    default_funding_rate_8h: float = 0.0001
    min_edge_pct: float = 0.0020
    horizon: int = 12
    max_hold_bars: int = 12
    sl_atr_mult: float = 2.0
    tp_atr_mult: float = 3.0
    max_open_trades: int = MAX_OPEN_TRADES
    max_risk_per_trade_pct: float = MAX_RISK_PER_TRADE_PCT
    max_total_open_risk_pct: float = MAX_TOTAL_OPEN_RISK_PCT
    max_daily_loss_pct: float = MAX_DAILY_LOSS_PCT
    max_directional_corr: float = DEFAULT_MAX_CORRELATION
    min_history_bars: int = 80
    top_n_universe: int = 30
    bars_per_year: int = 24 * 365

    def __post_init__(self) -> None:
        assert_market_config(
            MARKET_TYPE_FUTURES,
            self.leverage,
            FUTURES_REQUIRED_MARGIN_MODE,
            FUTURES_REQUIRED_POSITION_MODE,
        )


@dataclass
class _SimOpenPos:
    symbol: str
    side: str
    qty: float
    entry_price: float
    entry_bar_idx: int
    stop_loss: float
    take_profit: float
    liq_price: float
    risk_pct: float
    isolated_margin: float
    entry_fee: float
    entry_slippage: float
    funding_paid: float = 0.0
    bars_held: int = 0


@dataclass
class PortfolioSimResult:
    name: str
    initial_equity: float
    final_equity: float
    total_return_pct: float
    annualized_sharpe: float
    max_drawdown_pct: float
    total_trades: int
    win_rate: float
    total_fees: float
    total_slippage: float
    total_funding_paid: float
    liquidations: int
    exit_counts: dict[str, int] = field(default_factory=dict)
    max_concurrent_trades: int = 0
    max_concurrent_open_risk_pct: float = 0.0

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "initial_equity": round(self.initial_equity, 4),
            "final_equity": round(self.final_equity, 4),
            "total_return_pct": round(self.total_return_pct, 6),
            "annualized_sharpe": round(self.annualized_sharpe, 4),
            "max_drawdown_pct": round(self.max_drawdown_pct, 6),
            "total_trades": self.total_trades,
            "win_rate": round(self.win_rate, 4),
            "total_fees": round(self.total_fees, 4),
            "total_slippage": round(self.total_slippage, 4),
            "total_funding_paid": round(self.total_funding_paid, 4),
            "liquidations": self.liquidations,
            "exit_counts": self.exit_counts,
            "max_concurrent_trades": self.max_concurrent_trades,
            "max_concurrent_open_risk_pct": round(self.max_concurrent_open_risk_pct, 6),
        }


@dataclass
class PortfolioComparisonReport:
    oos_bars: int
    folds: int
    purge_bars: int
    universe_symbols_seen: int
    scanner: PortfolioSimResult
    ma_portfolio_baseline: PortfolioSimResult
    equal_weight_buy_and_hold: PortfolioSimResult
    beats_buy_and_hold: bool
    beats_ma_baseline: bool
    honest_assessment: str

    def to_dict(self) -> dict[str, object]:
        return {
            "oos_bars": self.oos_bars,
            "folds": self.folds,
            "purge_bars": self.purge_bars,
            "universe_symbols_seen": self.universe_symbols_seen,
            "scanner": self.scanner.to_dict(),
            "ma_portfolio_baseline": self.ma_portfolio_baseline.to_dict(),
            "equal_weight_buy_and_hold": self.equal_weight_buy_and_hold.to_dict(),
            "beats_buy_and_hold": self.beats_buy_and_hold,
            "beats_ma_baseline": self.beats_ma_baseline,
            "honest_assessment": self.honest_assessment,
        }


def _apply_cost(raw_price: float, is_buy: bool, spread_bps: float, slippage_bps: float) -> tuple[float, float]:
    frac = (spread_bps / 20_000.0) + (slippage_bps / 10_000.0)
    if is_buy:
        filled = raw_price * (1.0 + frac)
        return filled, filled - raw_price
    filled = raw_price * (1.0 - frac)
    return filled, raw_price - filled


def _simulate_portfolio_over_timeline(
    name: str,
    indicator_dfs: dict[str, pd.DataFrame],
    oos_timestamps: list[pd.Timestamp],
    candidates_by_time: dict[pd.Timestamp, list[RankedCandidate]],
    cfg: PortfolioBacktestConfig,
    spreads_bps: dict[str, float],
    funding_rates_8h: dict[str, float],
) -> PortfolioSimResult:
    """Bar-by-bar portfolio simulator executing signals from bar t at bar t+1 open."""
    risk_engine = PortfolioRiskEngine(
        leverage=cfg.leverage,
        max_open_trades=cfg.max_open_trades,
        max_risk_per_trade_pct=cfg.max_risk_per_trade_pct,
        max_total_open_risk_pct=cfg.max_total_open_risk_pct,
        max_daily_loss_pct=cfg.max_daily_loss_pct,
        max_directional_corr=cfg.max_directional_corr,
    )

    # Index each symbol's DataFrame by open_time for fast O(1) lookup.
    indexed: dict[str, pd.DataFrame] = {
        sym: df.set_index("open_time", drop=False) for sym, df in indicator_dfs.items()
    }

    equity = float(cfg.initial_equity)
    peak_equity = equity
    day_start_equity = equity
    current_day = oos_timestamps[0].date()
    daily_halted = False

    open_positions: dict[str, _SimOpenPos] = {}
    pending_entries: list[tuple[RankedCandidate, float]] = []

    closed_pnls: list[float] = []
    exit_counts: dict[str, int] = {}
    total_fees = 0.0
    total_slip = 0.0
    total_funding = 0.0
    liquidations = 0
    max_concurrent = 0
    max_open_risk_seen = 0.0
    eq_series: list[float] = []

    def _close_pos(sym: str, raw_exit_px: float, reason: str, liquidated: bool = False) -> None:
        nonlocal equity, total_fees, total_slip, total_funding, liquidations
        pos = open_positions.pop(sym)
        is_long = pos.side == "long"
        sp = spreads_bps.get(sym, cfg.spread_bps)

        if liquidated:
            exit_px = raw_exit_px
            exit_slip = 0.0
            exit_fee = pos.qty * exit_px * cfg.fee_rate
            net_pnl = -pos.isolated_margin - pos.entry_fee - pos.funding_paid
            liquidations += 1
        else:
            exit_px, unit_slip = _apply_cost(raw_exit_px, is_buy=(not is_long), spread_bps=sp, slippage_bps=cfg.slippage_bps)
            exit_slip = unit_slip * pos.qty
            exit_fee = pos.qty * exit_px * cfg.fee_rate
            gross = (exit_px - pos.entry_price) * pos.qty if is_long else (pos.entry_price - exit_px) * pos.qty
            net_pnl = gross - pos.entry_fee - exit_fee - pos.funding_paid
            if net_pnl < -(pos.isolated_margin + pos.entry_fee):
                net_pnl = -(pos.isolated_margin + pos.entry_fee)
                reason = "liquidation"
                liquidations += 1

        equity = max(0.0, equity + net_pnl)
        total_fees += pos.entry_fee + exit_fee
        total_slip += pos.entry_slippage + exit_slip
        total_funding += pos.funding_paid
        closed_pnls.append(net_pnl)
        exit_counts[reason] = exit_counts.get(reason, 0) + 1

    for bar_idx, ts in enumerate(oos_timestamps):
        # Reset UTC daily loss tracker at day rollover.
        if ts.date() != current_day:
            current_day = ts.date()
            unreal = 0.0
            for sym, pos in open_positions.items():
                if ts in indexed[sym].index:
                    px = float(indexed[sym].loc[ts, "open"])
                    unreal += (px - pos.entry_price) * pos.qty if pos.side == "long" else (pos.entry_price - px) * pos.qty
            day_start_equity = max(0.0, equity + unreal)
            daily_halted = False

        # 1. Execute pending entries decided at prior bar t-1 at THIS bar's open (no look-ahead).
        if pending_entries and not daily_halted and equity > 0:
            # Causal trailing returns strictly BEFORE ts for correlation gate.
            returns_before: dict[str, pd.Series] = {}
            for sym in set([c.symbol for c, _ in pending_entries] + list(open_positions.keys())):
                hist = indicator_dfs[sym]
                sub = hist[hist["open_time"] < ts]
                returns_before[sym] = sub["log_ret_1"]

            for cand, _ in pending_entries:
                if cand.symbol not in indexed or ts not in indexed[cand.symbol].index:
                    continue
                open_px = float(indexed[cand.symbol].loc[ts, "open"])
                sp = spreads_bps.get(cand.symbol, cfg.spread_bps)
                fill_px, unit_slip = _apply_cost(
                    open_px, is_buy=(cand.side == "long"), spread_bps=sp, slippage_bps=cfg.slippage_bps
                )
                # Shift SL/TP relative to actual next-open fill price preserving prior-bar ATR distances.
                sl_dist = abs(cand.entry_price - cand.stop_loss)
                tp_dist = abs(cand.take_profit - cand.entry_price)
                eff_sl = fill_px - sl_dist if cand.side == "long" else fill_px + sl_dist
                eff_tp = fill_px + tp_dist if cand.side == "long" else fill_px - tp_dist

                open_specs = [
                    OpenPositionSpec(
                        symbol=p.symbol,
                        side=p.side,
                        risk_pct=p.risk_pct,
                        entry_price=p.entry_price,
                        stop_loss=p.stop_loss,
                        take_profit=p.take_profit,
                        qty=p.qty,
                    )
                    for p in open_positions.values()
                ]
                dec = risk_engine.evaluate_candidate(
                    symbol=cand.symbol,
                    side=cand.side,
                    entry_price=fill_px,
                    stop_loss=eff_sl,
                    take_profit=eff_tp,
                    equity=equity,
                    day_start_equity=day_start_equity,
                    open_positions=open_specs,
                    returns_by_symbol=returns_before,
                    kill_switch_active=daily_halted,
                )
                if dec.kill_switch_tripped:
                    daily_halted = True
                    break
                if not dec.approved:
                    continue

                open_positions[cand.symbol] = _SimOpenPos(
                    symbol=cand.symbol,
                    side=dec.side,
                    qty=dec.qty,
                    entry_price=fill_px,
                    entry_bar_idx=bar_idx,
                    stop_loss=dec.stop_loss,
                    take_profit=dec.take_profit,
                    liq_price=dec.liquidation_price or 0.0,
                    risk_pct=dec.risk_pct,
                    isolated_margin=(dec.qty * fill_px) / cfg.leverage,
                    entry_fee=dec.qty * fill_px * cfg.fee_rate,
                    entry_slippage=unit_slip * dec.qty,
                )
                max_concurrent = max(max_concurrent, len(open_positions))
                max_open_risk_seen = max(
                    max_open_risk_seen, sum(p.risk_pct for p in open_positions.values())
                )
        pending_entries = []

        # 2. Apply 8h funding + intra-bar exits (Liquidation -> SL -> TP -> Time Limit)
        for sym in list(open_positions.keys()):
            if ts not in indexed[sym].index:
                continue
            bar = indexed[sym].loc[ts]
            o = float(bar["open"])
            h = float(bar["high"])
            l = float(bar["low"])
            c = float(bar["close"])
            pos = open_positions[sym]
            pos.bars_held += 1

            # 8h UTC funding timestamps
            if ts.hour in (0, 8, 16) and ts.minute == 0:
                fr = funding_rates_8h.get(sym, cfg.default_funding_rate_8h)
                sign = 1.0 if pos.side == "long" else -1.0
                pos.funding_paid += sign * pos.qty * c * fr

            is_long = pos.side == "long"
            gap_liq = (o <= pos.liq_price) if is_long else (o >= pos.liq_price)
            sl_hit = (l <= pos.stop_loss) if is_long else (h >= pos.stop_loss)
            tp_hit = (h >= pos.take_profit) if is_long else (l <= pos.take_profit)
            liq_hit = (l <= pos.liq_price) if is_long else (h >= pos.liq_price)

            if gap_liq:
                _close_pos(sym, o, reason="liquidation", liquidated=True)
            elif sl_hit:
                # Conservative: if both SL & TP hit inside same bar, SL wins.
                trig = min(o, pos.stop_loss) if is_long else max(o, pos.stop_loss)
                _close_pos(sym, trig, reason="stop_loss")
            elif liq_hit:
                _close_pos(sym, pos.liq_price, reason="liquidation", liquidated=True)
            elif tp_hit:
                trig = max(o, pos.take_profit) if is_long else min(o, pos.take_profit)
                _close_pos(sym, trig, reason="take_profit")
            elif pos.bars_held >= cfg.max_hold_bars:
                _close_pos(sym, c, reason="time_limit")

        # 3. Mark-to-market & 3% daily loss limit check
        unreal = 0.0
        for sym, pos in open_positions.items():
            if ts in indexed[sym].index:
                c = float(indexed[sym].loc[ts, "close"])
                gross = (c - pos.entry_price) * pos.qty if pos.side == "long" else (pos.entry_price - c) * pos.qty
                unreal += gross - pos.entry_fee - pos.funding_paid

        mtm_equity = max(0.0, equity + unreal)
        if day_start_equity > 0 and (mtm_equity - day_start_equity) / day_start_equity <= -cfg.max_daily_loss_pct:
            daily_halted = True
            for sym in list(open_positions.keys()):
                if ts in indexed[sym].index:
                    _close_pos(sym, float(indexed[sym].loc[ts, "close"]), reason="daily_loss_limit")
            mtm_equity = equity

        peak_equity = max(peak_equity, mtm_equity)
        eq_series.append(mtm_equity)

        # 4. After exits & bar close, scan ranked candidates for next-bar entry (bar_idx + 1)
        if not daily_halted and len(open_positions) < cfg.max_open_trades:
            ranked = candidates_by_time.get(ts, [])
            for cand in ranked:
                if cand.passes_min_edge and cand.symbol not in open_positions:
                    pending_entries.append((cand, cand.expected_net_return))

    # Close any remaining open positions at final OOS bar close.
    final_ts = oos_timestamps[-1]
    for sym in list(open_positions.keys()):
        if final_ts in indexed[sym].index:
            _close_pos(sym, float(indexed[sym].loc[final_ts, "close"]), reason="end_of_backtest")
    if eq_series:
        eq_series[-1] = equity

    eq_s = pd.Series(eq_series, dtype=float)
    rets = eq_s.pct_change().dropna()
    rets = rets[np.isfinite(rets)]
    sharpe = (
        float((rets.mean() / rets.std(ddof=0)) * math.sqrt(cfg.bars_per_year))
        if len(rets) > 1 and rets.std(ddof=0) > 0
        else 0.0
    )
    peaks = eq_s.cummax()
    dd = ((peaks - eq_s) / peaks.replace(0.0, np.nan)).fillna(0.0)
    max_dd = float(dd.max()) if len(dd) else 0.0
    wins = sum(1 for p in closed_pnls if p > 0)

    return PortfolioSimResult(
        name=name,
        initial_equity=cfg.initial_equity,
        final_equity=equity,
        total_return_pct=(equity - cfg.initial_equity) / cfg.initial_equity,
        annualized_sharpe=sharpe,
        max_drawdown_pct=max_dd,
        total_trades=len(closed_pnls),
        win_rate=(wins / len(closed_pnls)) if closed_pnls else 0.0,
        total_fees=total_fees,
        total_slippage=total_slip,
        total_funding_paid=total_funding,
        liquidations=liquidations,
        exit_counts=exit_counts,
        max_concurrent_trades=max_concurrent,
        max_concurrent_open_risk_pct=max_open_risk_seen,
    )


def _equal_weight_buy_and_hold(
    indicator_dfs: dict[str, pd.DataFrame],
    oos_timestamps: list[pd.Timestamp],
    eligible_at_start: list[str],
    cfg: PortfolioBacktestConfig,
    spreads_bps: dict[str, float],
) -> PortfolioSimResult:
    """1x unleveraged equal-weight Buy-and-Hold across point-in-time eligible symbols."""
    if not eligible_at_start or len(oos_timestamps) < 2:
        return PortfolioSimResult(
            name="equal_weight_buy_and_hold",
            initial_equity=cfg.initial_equity,
            final_equity=cfg.initial_equity,
            total_return_pct=0.0,
            annualized_sharpe=0.0,
            max_drawdown_pct=0.0,
            total_trades=0,
            win_rate=0.0,
            total_fees=0.0,
            total_slippage=0.0,
            total_funding_paid=0.0,
            liquidations=0,
        )

    indexed = {s: indicator_dfs[s].set_index("open_time", drop=False) for s in eligible_at_start}
    t_entry = oos_timestamps[1]
    t_exit = oos_timestamps[-1]

    alloc = cfg.initial_equity / len(eligible_at_start)
    qtys: dict[str, float] = {}
    fees = 0.0
    slip = 0.0

    for sym in eligible_at_start:
        if t_entry not in indexed[sym].index:
            continue
        raw_px = float(indexed[sym].loc[t_entry, "open"])
        fill_px, u_slip = _apply_cost(raw_px, True, spreads_bps.get(sym, cfg.spread_bps), cfg.slippage_bps)
        qty = (alloc / (1.0 + cfg.fee_rate)) / fill_px
        qtys[sym] = qty
        fees += qty * fill_px * cfg.fee_rate
        slip += qty * u_slip

    eq_curve: list[float] = []
    for ts in oos_timestamps[1:]:
        val = 0.0
        for sym, qty in qtys.items():
            if ts in indexed[sym].index:
                val += qty * float(indexed[sym].loc[ts, "close"])
            else:
                # Forward-mark last known close if missing bar
                sub = indicator_dfs[sym]
                prev = sub[sub["open_time"] <= ts]
                if len(prev) > 0:
                    val += qty * float(prev["close"].iloc[-1])
        eq_curve.append(val)

    # Apply exit cost on final bar
    final_val = 0.0
    wins = 0
    for sym, qty in qtys.items():
        if t_exit in indexed[sym].index:
            raw_exit = float(indexed[sym].loc[t_exit, "close"])
        else:
            raw_exit = float(indicator_dfs[sym]["close"].iloc[-1])
        exit_px, u_slip = _apply_cost(raw_exit, False, spreads_bps.get(sym, cfg.spread_bps), cfg.slippage_bps)
        ex_fee = qty * exit_px * cfg.fee_rate
        fees += ex_fee
        slip += qty * u_slip
        net_val = qty * exit_px - ex_fee
        final_val += net_val
        if net_val > alloc:
            wins += 1

    if eq_curve:
        eq_curve[-1] = final_val

    eq_s = pd.Series(eq_curve, dtype=float)
    rets = eq_s.pct_change().dropna()
    rets = rets[np.isfinite(rets)]
    sharpe = (
        float((rets.mean() / rets.std(ddof=0)) * math.sqrt(cfg.bars_per_year))
        if len(rets) > 1 and rets.std(ddof=0) > 0
        else 0.0
    )
    peaks = eq_s.cummax()
    max_dd = float(((peaks - eq_s) / peaks.replace(0.0, np.nan)).fillna(0.0).max()) if len(eq_s) else 0.0

    return PortfolioSimResult(
        name="equal_weight_buy_and_hold",
        initial_equity=cfg.initial_equity,
        final_equity=final_val,
        total_return_pct=(final_val - cfg.initial_equity) / cfg.initial_equity,
        annualized_sharpe=sharpe,
        max_drawdown_pct=max_dd,
        total_trades=len(qtys),
        win_rate=(wins / len(qtys)) if qtys else 0.0,
        total_fees=fees,
        total_slippage=slip,
        total_funding_paid=0.0,
        liquidations=0,
        exit_counts={"end_of_backtest": len(qtys)},
    )


def run_portfolio_walk_forward_backtest(
    candles_by_symbol: dict[str, pd.DataFrame],
    config: PortfolioBacktestConfig | None = None,
    spreads_bps: dict[str, float] | None = None,
    funding_rates_8h: dict[str, float] | None = None,
    initial_train_bars: int = 200,
    test_fold_bars: int = 60,
    purge_bars: int | None = None,
    random_state: int = 42,
) -> PortfolioComparisonReport:
    """Run purged walk-forward whole-portfolio backtest vs MA portfolio & Equal-Weight Buy-and-Hold."""
    cfg = config or PortfolioBacktestConfig()
    eff_purge = purge_bars if purge_bars is not None else (cfg.horizon + 1)
    if eff_purge < cfg.horizon:
        raise ValueError(f"purge_bars ({eff_purge}) must be >= horizon ({cfg.horizon}).")

    spread_map = spreads_bps or {}
    funding_map = funding_rates_8h or {}

    # Precompute strictly causal indicators per symbol (proven zero look-ahead in Module 2).
    indicator_dfs: dict[str, pd.DataFrame] = {}
    all_times_set: set[pd.Timestamp] = set()
    for sym, df in candles_by_symbol.items():
        if len(df) < 60:
            continue
        ind = compute_indicators(df)
        ind["open_time"] = pd.to_datetime(ind["open_time"], utc=True)
        indicator_dfs[sym] = ind
        all_times_set.update(ind["open_time"].tolist())

    timeline = sorted(all_times_set)
    if len(timeline) < initial_train_bars + eff_purge + test_fold_bars:
        raise ValueError(
            f"Insufficient common timeline ({len(timeline)} bars) for portfolio walk-forward."
        )

    indexed = {s: df.set_index("open_time", drop=False) for s, df in indicator_dfs.items()}

    scanner_cands_by_time: dict[pd.Timestamp, list[RankedCandidate]] = {}
    ma_cands_by_time: dict[pd.Timestamp, list[RankedCandidate]] = {}
    oos_timestamps: list[pd.Timestamp] = []
    symbols_seen: set[str] = set()
    folds = 0
    train_end_idx = initial_train_bars

    while True:
        test_start_idx = train_end_idx + eff_purge
        test_end_idx = test_start_idx + test_fold_bars
        if test_end_idx > len(timeline):
            break

        train_cutoff_ts = timeline[train_end_idx - 1]
        # Train strictly using labels ending <= train_cutoff_ts (zero fold leakage!).
        train_df = build_pooled_regression_dataset(
            candles_by_symbol,
            horizon=cfg.horizon,
            as_of_end=train_cutoff_ts,
            purge_bars=0,  # train_cutoff_ts already leaves `eff_purge` bars before test_start_idx
        )
        model = train_pooled_return_model(train_df, random_state=random_state)

        for ts in timeline[test_start_idx:test_end_idx]:
            oos_timestamps.append(ts)
            eligible = select_point_in_time_universe(
                indicator_dfs,
                as_of_time=ts,
                top_n=cfg.top_n_universe,
                min_history_bars=cfg.min_history_bars,
                max_spread_bps=10.0,
                spreads_bps=spread_map,
            )
            symbols_seen.update(eligible)
            if not eligible:
                continue

            latest_rows = {s: indexed[s].loc[ts] for s in eligible if ts in indexed[s].index}
            scanner_cands_by_time[ts] = rank_candidates_from_features(
                model=model,
                latest_rows_by_symbol=latest_rows,
                spreads_bps=spread_map,
                funding_rates_8h=funding_map,
                fee_rate=cfg.fee_rate,
                slippage_bps=cfg.slippage_bps,
                horizon_hours=cfg.horizon,
                min_edge_pct=cfg.min_edge_pct,
                leverage=cfg.leverage,
                sl_atr_mult=cfg.sl_atr_mult,
                tp_atr_mult=cfg.tp_atr_mult,
                max_hold_bars=cfg.max_hold_bars,
            )

            # Simple causal MA cross-sectional baseline (rank by |sma_10_50_ratio| > 0.005)
            ma_list: list[RankedCandidate] = []
            for s, row in latest_rows.items():
                ratio = float(row["sma_10_50_ratio"])
                atr = float(row["atr_14"])
                px = float(row["close"])
                if not (math.isfinite(ratio) and math.isfinite(atr) and atr > 0 and px > 0):
                    continue
                side = "long" if ratio >= 0 else "short"
                sl_d = min(atr * cfg.sl_atr_mult, px * 0.15)
                tp_d = atr * cfg.tp_atr_mult
                ma_list.append(
                    RankedCandidate(
                        symbol=s,
                        side=side,
                        expected_gross_return=ratio,
                        estimated_cost=2 * cfg.fee_rate,
                        expected_net_return=abs(ratio) - 2 * cfg.fee_rate,
                        entry_price=px,
                        atr_14=atr,
                        stop_loss=(px - sl_d) if side == "long" else (px + sl_d),
                        take_profit=(px + tp_d) if side == "long" else (px - tp_d),
                        max_hold_bars=cfg.max_hold_bars,
                        spread_bps=spread_map.get(s, cfg.spread_bps),
                        funding_rate_8h=funding_map.get(s, cfg.default_funding_rate_8h),
                        passes_min_edge=(abs(ratio) >= 0.005),
                    )
                )
            ma_list.sort(key=lambda c: c.expected_net_return, reverse=True)
            ma_cands_by_time[ts] = ma_list

        folds += 1
        train_end_idx = test_end_idx

    scanner_res = _simulate_portfolio_over_timeline(
        "lightgbm_multi_coin_scanner",
        indicator_dfs,
        oos_timestamps,
        scanner_cands_by_time,
        cfg,
        spread_map,
        funding_map,
    )
    ma_res = _simulate_portfolio_over_timeline(
        "simple_ma_portfolio_baseline",
        indicator_dfs,
        oos_timestamps,
        ma_cands_by_time,
        cfg,
        spread_map,
        funding_map,
    )
    eligible_start = select_point_in_time_universe(
        indicator_dfs,
        as_of_time=oos_timestamps[0],
        top_n=cfg.top_n_universe,
        min_history_bars=cfg.min_history_bars,
        max_spread_bps=10.0,
        spreads_bps=spread_map,
    )
    bh_res = _equal_weight_buy_and_hold(indicator_dfs, oos_timestamps, eligible_start, cfg, spread_map)

    beats_bh = scanner_res.total_return_pct > bh_res.total_return_pct
    beats_ma = scanner_res.total_return_pct > ma_res.total_return_pct

    if scanner_res.total_trades == 0:
        assessment = (
            f"NO TRADES TAKEN (VALID): No coin cleared min_edge={cfg.min_edge_pct:.2%} after costs/funding. "
            f"Scanner=0.00% vs Equal-Weight B&H={bh_res.total_return_pct:.2%}, MA={ma_res.total_return_pct:.2%}."
        )
    elif scanner_res.total_return_pct <= 0:
        assessment = (
            f"POOR / NEGATIVE OOS PORTFOLIO RETURN ({scanner_res.total_return_pct:.2%}, Sharpe={scanner_res.annualized_sharpe:.2f}) "
            f"vs Equal-Weight B&H={bh_res.total_return_pct:.2%}, MA={ma_res.total_return_pct:.2%}."
        )
    elif beats_bh and beats_ma:
        assessment = (
            f"OUTPERFORMED BOTH PORTFOLIO BASELINES OOS: Scanner={scanner_res.total_return_pct:.2%} "
            f"(Sharpe={scanner_res.annualized_sharpe:.2f}) vs B&H={bh_res.total_return_pct:.2%}, MA={ma_res.total_return_pct:.2%}."
        )
    else:
        assessment = (
            f"UNDERPERFORMED AT LEAST ONE PORTFOLIO BASELINE OOS: Scanner={scanner_res.total_return_pct:.2%} "
            f"vs B&H={bh_res.total_return_pct:.2%}, MA={ma_res.total_return_pct:.2%}."
        )

    return PortfolioComparisonReport(
        oos_bars=len(oos_timestamps),
        folds=folds,
        purge_bars=eff_purge,
        universe_symbols_seen=len(symbols_seen),
        scanner=scanner_res,
        ma_portfolio_baseline=ma_res,
        equal_weight_buy_and_hold=bh_res,
        beats_buy_and_hold=beats_bh,
        beats_ma_baseline=beats_ma,
        honest_assessment=assessment,
    )
