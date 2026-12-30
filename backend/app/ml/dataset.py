"""Leak-free supervised dataset builder and baseline signal generators."""

from __future__ import annotations

import numpy as np
import pandas as pd

from app.indicators.engine import FEATURE_COLUMNS, compute_indicators
from app.safety import MARKET_TYPE_SPOT


def build_supervised_dataset(
    candles_df: pd.DataFrame,
    horizon: int = 4,
) -> pd.DataFrame:
    """Compute strictly causal features and forward next-open-to-horizon-close labels.

    Row t uses features from 0..t and predicts forward return from open[t+1] to close[t+horizon].
    Rows lacking full warmup or full forward horizon are dropped cleanly (no lookahead fill).
    """
    if horizon < 1:
        raise ValueError("horizon must be >= 1")

    df = compute_indicators(candles_df).copy()
    # Entry occurs at bar t+1 open; exit benchmark is bar t+horizon close.
    next_open = df["open"].shift(-1)
    future_close = df["close"].shift(-horizon)
    df["fwd_return"] = (future_close - next_open) / next_open
    df["target"] = (df["fwd_return"] > 0.0).astype(float)

    required_cols = list(FEATURE_COLUMNS) + ["fwd_return", "target", "atr_14"]
    clean = df.dropna(subset=required_cols).reset_index(drop=True)
    clean["target"] = clean["target"].astype(int)
    return clean


def probabilities_to_signals(
    probs: np.ndarray,
    market_type: str,
    threshold: float = 0.55,
) -> np.ndarray:
    """Convert predicted P(up) probabilities into directional signals respecting market_type."""
    if not (0.5 <= threshold < 1.0):
        raise ValueError("threshold must be in [0.5, 1.0)")
    p = np.asarray(probs, dtype=float)
    signals = np.zeros(len(p), dtype=int)
    signals[p >= threshold] = 1
    if market_type != MARKET_TYPE_SPOT:
        signals[p <= (1.0 - threshold)] = -1
    return signals


def sma_crossover_signals(df: pd.DataFrame, market_type: str) -> np.ndarray:
    """Simple Moving Average crossover baseline (SMA 10 vs SMA 50), strictly causal."""
    if "sma_10" not in df.columns or "sma_50" not in df.columns:
        df = compute_indicators(df)
    sig = np.zeros(len(df), dtype=int)
    valid = df["sma_10"].notna() & df["sma_50"].notna()
    long_mask = valid & (df["sma_10"] > df["sma_50"])
    short_mask = valid & (df["sma_10"] < df["sma_50"])
    sig[long_mask.to_numpy()] = 1
    if market_type != MARKET_TYPE_SPOT:
        sig[short_mask.to_numpy()] = -1
    return sig


def buy_and_hold_signals(length: int) -> np.ndarray:
    """Buy-and-Hold benchmark signal: long from bar 0 through the end of the test window."""
    return np.ones(length, dtype=int)
