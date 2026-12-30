"""Causal Multi-Timeframe (MTF) analysis: 4h & Daily trend alignment + 1h entry confirmation.

Strict anti-lookahead guarantee:
- 4h and Daily bars are resampled from strictly closed 1h UTC candles.
- A 4h or Daily bar ONLY becomes visible to 1h bars at `h1.close_time >= htf.close_time`
  via `pd.merge_asof(..., direction="backward")`. An unfinished 4h or daily bar is NEVER leaked.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from app.indicators.engine import compute_indicators


def _resample_closed_htf(h1_df: pd.DataFrame, freq: str, expected_bars: int) -> pd.DataFrame:
    """Resample closed 1h UTC candles into strictly closed higher-timeframe bars."""
    df = h1_df[["open_time", "close_time", "open", "high", "low", "close", "volume"]].copy()
    df["open_time"] = pd.to_datetime(df["open_time"], utc=True)
    df["close_time"] = pd.to_datetime(df["close_time"], utc=True)
    df["bucket"] = df["open_time"].dt.floor(freq)

    agg = (
        df.groupby("bucket", as_index=False)
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
            last_close_time=("close_time", "max"),
            bar_count=("open", "count"),
        )
        .sort_values("bucket")
        .reset_index(drop=True)
    )
    delta = pd.Timedelta(freq)
    agg["htf_close_time"] = agg["bucket"] + delta
    # Strictly drop any partial/unfinished HTF bar whose close hasn't completed yet!
    agg = agg[agg["last_close_time"] >= agg["htf_close_time"]].reset_index(drop=True)
    if len(agg) == 0:
        return agg

    # Keep only bars with reasonable completeness (>= half expected bars to tolerate occasional exchange outage)
    agg = agg[agg["bar_count"] >= max(1, expected_bars // 2)].reset_index(drop=True)
    return agg


def compute_mtf_analysis(
    h1_df: pd.DataFrame,
    funding_df: pd.DataFrame | None = None,
    compute_volume_profile: bool = True,
) -> pd.DataFrame:
    """Attach strictly causal 4h & Daily trend state + 1h entry features (EMA/RSI/MACD/VWAP/ATR/VP/Funding)."""
    base = compute_indicators(
        h1_df, funding_df=funding_df, compute_volume_profile=compute_volume_profile
    )
    if "open_time" not in base.columns:
        raise ValueError("compute_mtf_analysis requires UTC 'open_time' column.")
    if "close_time" not in base.columns:
        base["close_time"] = base["open_time"] + pd.Timedelta(hours=1)

    # 1. Closed 4h bars -> EMA(20) vs EMA(50) trend
    h4 = _resample_closed_htf(base, freq="4h", expected_bars=4)
    if len(h4) > 0:
        h4["ema_20_4h"] = h4["close"].ewm(span=20, adjust=False, min_periods=20).mean()
        h4["ema_50_4h"] = h4["close"].ewm(span=50, adjust=False, min_periods=50).mean()
        h4["trend_4h"] = np.where(
            h4["ema_50_4h"].isna(),
            0,
            np.where(h4["ema_20_4h"] > h4["ema_50_4h"], 1, -1),
        )
        base = pd.merge_asof(
            base.sort_values("close_time"),
            h4[["htf_close_time", "ema_20_4h", "ema_50_4h", "trend_4h"]].sort_values(
                "htf_close_time"
            ),
            left_on="close_time",
            right_on="htf_close_time",
            direction="backward",
        ).drop(columns=["htf_close_time"])
    else:
        base["ema_20_4h"] = np.nan
        base["ema_50_4h"] = np.nan
        base["trend_4h"] = 0

    # 2. Closed Daily (1D) bars -> EMA(10) vs EMA(30) trend
    d1 = _resample_closed_htf(base, freq="1D", expected_bars=24)
    if len(d1) > 0:
        d1["ema_10_1d"] = d1["close"].ewm(span=10, adjust=False, min_periods=10).mean()
        d1["ema_30_1d"] = d1["close"].ewm(span=30, adjust=False, min_periods=30).mean()
        d1["trend_1d"] = np.where(
            d1["ema_30_1d"].isna(),
            0,
            np.where(d1["ema_10_1d"] > d1["ema_30_1d"], 1, -1),
        )
        base = pd.merge_asof(
            base.sort_values("close_time"),
            d1[["htf_close_time", "ema_10_1d", "ema_30_1d", "trend_1d"]].sort_values(
                "htf_close_time"
            ),
            left_on="close_time",
            right_on="htf_close_time",
            direction="backward",
        ).drop(columns=["htf_close_time"])
    else:
        base["ema_10_1d"] = np.nan
        base["ema_30_1d"] = np.nan
        base["trend_1d"] = 0

    base["trend_4h"] = base["trend_4h"].fillna(0).astype(int)
    base["trend_1d"] = base["trend_1d"].fillna(0).astype(int)

    # Higher-timeframe alignment: +1 when 4h & Daily both up; -1 when both down; 0 otherwise.
    base["mtf_trend_bias"] = np.where(
        (base["trend_4h"] == 1) & (base["trend_1d"] == 1),
        1,
        np.where((base["trend_4h"] == -1) & (base["trend_1d"] == -1), -1, 0),
    )

    # 3. 1h entry confirmation strictly gated by 4h/daily trend:
    # Long: MTF uptrend (+1), close > VWAP, MACD hist > 0, 45 <= RSI <= 68, not paying extreme positive funding
    # Short: MTF downtrend (-1), close < VWAP, MACD hist < 0, 32 <= RSI <= 55, not paying extreme negative funding
    long_cond = (
        (base["mtf_trend_bias"] == 1)
        & (base["close_to_vwap"] > 0.0)
        & (base["macd_hist"] > 0.0)
        & (base["rsi_14"] >= 45.0)
        & (base["rsi_14"] <= 68.0)
        & (base["funding_rate_8h"] < 0.0005)
    )
    short_cond = (
        (base["mtf_trend_bias"] == -1)
        & (base["close_to_vwap"] < 0.0)
        & (base["macd_hist"] < 0.0)
        & (base["rsi_14"] >= 32.0)
        & (base["rsi_14"] <= 55.0)
        & (base["funding_rate_8h"] > -0.0005)
    )
    base["mtf_entry_signal"] = np.where(long_cond, 1, np.where(short_cond, -1, 0)).astype(int)
    return base.reset_index(drop=True)
