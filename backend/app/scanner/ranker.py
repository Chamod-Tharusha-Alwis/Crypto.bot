"""Cross-coin LightGBM expected-return ranker net of fees, spread, slippage, and funding."""

from __future__ import annotations

from dataclasses import dataclass
import math

import lightgbm as lgb
import numpy as np
import pandas as pd

from app.indicators.engine import FEATURE_COLUMNS, compute_indicators
from app.safety import (
    FUTURES_DEFAULT_LEVERAGE,
    assert_stop_before_liquidation,
    estimate_isolated_liquidation_price,
)


@dataclass(frozen=True)
class RankedCandidate:
    symbol: str
    side: str  # "long" or "short"
    expected_gross_return: float
    estimated_cost: float
    expected_net_return: float
    entry_price: float
    atr_14: float
    stop_loss: float
    take_profit: float
    max_hold_bars: int
    spread_bps: float
    funding_rate_8h: float
    passes_min_edge: bool


def build_pooled_regression_dataset(
    candles_by_symbol: dict[str, pd.DataFrame],
    horizon: int = 12,
    as_of_end: pd.Timestamp | None = None,
    purge_bars: int = 0,
) -> pd.DataFrame:
    """Build strictly causal pooled multi-coin dataset predicting next-open to horizon-close return.

    When `as_of_end` is given, only training rows whose FORWARD LABEL (`close_time[t+horizon]`)
    is strictly <= `as_of_end - purge_bars` are included (zero look-ahead leakage!).
    """
    frames: list[pd.DataFrame] = []
    for sym, raw_df in candles_by_symbol.items():
        if len(raw_df) < 60 + horizon:
            continue
        df = compute_indicators(raw_df).copy()
        next_open = df["open"].shift(-1)
        future_close = df["close"].shift(-horizon)
        df["fwd_return"] = ((future_close - next_open) / next_open).clip(-0.25, 0.25)
        df["label_end_time"] = df["open_time"].shift(-horizon)
        df["symbol"] = sym

        if as_of_end is not None:
            # Strictly ensure neither features nor forward labels touch the test fold or purge gap.
            cutoff = as_of_end - pd.Timedelta(hours=purge_bars)
            df = df[df["label_end_time"] <= cutoff]

        clean = df.dropna(subset=list(FEATURE_COLUMNS) + ["fwd_return", "atr_14"])
        if len(clean) > 0:
            frames.append(clean)

    if not frames:
        raise ValueError("No valid training rows available for multi-coin model.")
    return pd.concat(frames, ignore_index=True)


def train_pooled_return_model(
    train_df: pd.DataFrame,
    random_state: int = 42,
) -> lgb.Booster:
    """Train a conservative Huber-loss LightGBM regressor for forward expected return."""
    params = {
        "objective": "huber",
        "metric": "l1",
        "learning_rate": 0.03,
        "num_leaves": 15,
        "max_depth": 4,
        "min_data_in_leaf": max(15, len(train_df) // 40),
        "feature_fraction": 0.8,
        "bagging_fraction": 0.8,
        "bagging_freq": 1,
        "lambda_l1": 1.0,
        "lambda_l2": 2.0,
        "verbose": -1,
        "seed": random_state,
        "deterministic": True,
        "num_threads": 2,
    }
    ds = lgb.Dataset(train_df[list(FEATURE_COLUMNS)], label=train_df["fwd_return"].to_numpy())
    return lgb.train(params, ds, num_boost_round=80)


def estimate_round_trip_cost(
    side: str,
    fee_rate: float = 0.0005,
    spread_bps: float = 4.0,
    slippage_bps: float = 3.0,
    funding_rate_8h: float = 0.0001,
    horizon_hours: int = 12,
) -> float:
    """Estimate round-trip fractional cost: 2x fee + spread + 2x slippage + expected funding."""
    fee_cost = 2.0 * fee_rate
    spread_cost = spread_bps / 10_000.0
    slip_cost = 2.0 * (slippage_bps / 10_000.0)
    sign = 1.0 if side == "long" else -1.0
    funding_cost = sign * funding_rate_8h * (horizon_hours / 8.0)
    return fee_cost + spread_cost + slip_cost + funding_cost


def rank_candidates_from_features(
    model: lgb.Booster,
    latest_rows_by_symbol: dict[str, pd.Series],
    spreads_bps: dict[str, float] | None = None,
    funding_rates_8h: dict[str, float] | None = None,
    fee_rate: float = 0.0005,
    slippage_bps: float = 3.0,
    horizon_hours: int = 12,
    min_edge_pct: float = 0.0020,
    leverage: int = FUTURES_DEFAULT_LEVERAGE,
    sl_atr_mult: float = 2.0,
    tp_atr_mult: float = 3.0,
    max_hold_bars: int = 12,
) -> list[RankedCandidate]:
    """Rank coins by expected net return after fees, spread, slippage, and funding.

    Only coins with `expected_net_return >= min_edge_pct` are marked `passes_min_edge=True`.
    Zero tradable candidates is an explicitly valid result ("no trade").
    """
    candidates: list[RankedCandidate] = []
    valid_syms: list[str] = []
    feat_rows: list[list[float]] = []

    for sym, row in latest_rows_by_symbol.items():
        vals = [float(row[c]) for c in FEATURE_COLUMNS]
        atr = float(row["atr_14"])
        px = float(row["close"])
        if any(not math.isfinite(v) for v in vals) or not math.isfinite(atr) or atr <= 0 or px <= 0:
            continue
        valid_syms.append(sym)
        feat_rows.append(vals)

    if not valid_syms:
        return []

    X = pd.DataFrame(feat_rows, columns=list(FEATURE_COLUMNS))
    preds = model.predict(X)

    for sym, raw_pred in zip(valid_syms, preds):
        row = latest_rows_by_symbol[sym]
        entry_px = float(row["close"])
        atr = float(row["atr_14"])
        gross_ret = float(raw_pred)
        side = "long" if gross_ret >= 0 else "short"

        sp_bps = float((spreads_bps or {}).get(sym, 4.0))
        fr_8h = float((funding_rates_8h or {}).get(sym, 0.0001))
        est_cost = estimate_round_trip_cost(
            side=side,
            fee_rate=fee_rate,
            spread_bps=sp_bps,
            slippage_bps=slippage_bps,
            funding_rate_8h=fr_8h,
            horizon_hours=horizon_hours,
        )
        net_ret = abs(gross_ret) - est_cost

        # Compute pre-liquidation stop-loss & take-profit
        liq_px = estimate_isolated_liquidation_price(side, entry_px, leverage)
        max_safe_sl_dist = abs(entry_px - liq_px) * 0.45
        sl_dist = min(atr * sl_atr_mult, max_safe_sl_dist)
        tp_dist = atr * tp_atr_mult

        if side == "long":
            stop_loss = entry_px - sl_dist
            take_profit = entry_px + tp_dist
        else:
            stop_loss = entry_px + sl_dist
            take_profit = entry_px - tp_dist

        assert_stop_before_liquidation(side, entry_px, stop_loss, leverage)

        candidates.append(
            RankedCandidate(
                symbol=sym,
                side=side,
                expected_gross_return=gross_ret,
                estimated_cost=est_cost,
                expected_net_return=net_ret,
                entry_price=entry_px,
                atr_14=atr,
                stop_loss=stop_loss,
                take_profit=take_profit,
                max_hold_bars=max_hold_bars,
                spread_bps=sp_bps,
                funding_rate_8h=fr_8h,
                passes_min_edge=(net_ret >= min_edge_pct),
            )
        )

    candidates.sort(key=lambda c: c.expected_net_return, reverse=True)
    return candidates
