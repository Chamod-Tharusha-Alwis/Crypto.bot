"""Causal OHLCV indicator computation: returns, moving averages, Wilder RSI, Wilder ATR, volume.

Every calculation at row t strictly depends only on bars 0..t (never shifted backward or centered).
"""

from __future__ import annotations

import numpy as np
import pandas as pd

REQUIRED_OHLCV_COLUMNS = ("open", "high", "low", "close", "volume")

# Stationary model feature columns produced by compute_indicators().
FEATURE_COLUMNS: tuple[str, ...] = (
    "ret_1",
    "ret_3",
    "ret_6",
    "ret_12",
    "ret_24",
    "log_ret_1",
    "realized_vol_24",
    "close_to_sma_10",
    "close_to_sma_20",
    "close_to_sma_50",
    "sma_10_50_ratio",
    "ema_12_26_diff",
    "rsi_14",
    "atr_pct_14",
    "vol_ratio_20",
    "vol_zscore_20",
    "obv_delta_10",
)


def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """Compute causal returns, moving averages, RSI, ATR, and volume features.

    Expects `df` sorted chronologically ascending by `open_time` (if present).
    Does not mutate input DataFrame. Never backfills NaNs from future bars.
    """
    missing = [c for c in REQUIRED_OHLCV_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(f"Missing required OHLCV columns: {missing}")

    out = df.copy()
    if "open_time" in out.columns:
        out = out.sort_values("open_time").reset_index(drop=True)

    close = out["close"].astype(float)
    high = out["high"].astype(float)
    low = out["low"].astype(float)
    volume = out["volume"].astype(float)
    prev_close = close.shift(1)

    # 1. Returns & realized volatility (causal)
    out["ret_1"] = close.pct_change(1)
    out["ret_3"] = close.pct_change(3)
    out["ret_6"] = close.pct_change(6)
    out["ret_12"] = close.pct_change(12)
    out["ret_24"] = close.pct_change(24)
    out["log_ret_1"] = np.log(close / prev_close)
    out["realized_vol_24"] = out["log_ret_1"].rolling(window=24, min_periods=24).std(ddof=0)

    # 2. Moving averages (SMA & EMA, causal)
    out["sma_10"] = close.rolling(window=10, min_periods=10).mean()
    out["sma_20"] = close.rolling(window=20, min_periods=20).mean()
    out["sma_50"] = close.rolling(window=50, min_periods=50).mean()
    out["ema_12"] = close.ewm(span=12, adjust=False, min_periods=12).mean()
    out["ema_26"] = close.ewm(span=26, adjust=False, min_periods=26).mean()

    out["close_to_sma_10"] = (close / out["sma_10"]) - 1.0
    out["close_to_sma_20"] = (close / out["sma_20"]) - 1.0
    out["close_to_sma_50"] = (close / out["sma_50"]) - 1.0
    out["sma_10_50_ratio"] = (out["sma_10"] / out["sma_50"]) - 1.0
    out["ema_12_26_diff"] = (out["ema_12"] - out["ema_26"]) / close

    # 3. Wilder RSI(14) (causal)
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / 14.0, adjust=False, min_periods=14).mean()
    avg_loss = loss.ewm(alpha=1.0 / 14.0, adjust=False, min_periods=14).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    # Handle flat-up (avg_loss == 0, avg_gain > 0 -> 100) and flat-zero (both 0 -> 50)
    rsi = np.where((avg_loss == 0.0) & (avg_gain > 0.0), 100.0, rsi)
    rsi = np.where((avg_loss == 0.0) & (avg_gain == 0.0), 50.0, rsi)
    out["rsi_14"] = pd.Series(rsi, index=out.index).where(avg_gain.notna())

    # 4. Wilder ATR(14) (causal)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    # First bar True Range is high - low (since prev_close is NaN)
    out["atr_14"] = tr.ewm(alpha=1.0 / 14.0, adjust=False, min_periods=14).mean()
    out["atr_pct_14"] = out["atr_14"] / close

    # 5. Volume features (causal)
    vol_sma_20 = volume.rolling(window=20, min_periods=20).mean()
    vol_std_20 = volume.rolling(window=20, min_periods=20).std(ddof=0)
    out["vol_sma_20"] = vol_sma_20
    out["vol_ratio_20"] = volume / vol_sma_20.replace(0.0, np.nan)
    out["vol_zscore_20"] = ((volume - vol_sma_20) / vol_std_20.replace(0.0, np.nan)).fillna(
        0.0
    ).where(vol_sma_20.notna())

    direction = np.sign(delta.fillna(0.0))
    obv = (direction * volume).cumsum()
    out["obv"] = obv
    out["obv_delta_10"] = (obv - obv.shift(10)) / (vol_sma_20 * 10.0).replace(0.0, np.nan)

    return out
