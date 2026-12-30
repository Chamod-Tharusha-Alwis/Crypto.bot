"""Causal OHLCV indicator engine: returns, SMA/EMA, MACD, VWAP, Wilder RSI, Wilder ATR,
volume, causal rolling volume profile (POC/VAH/VAL), and causal funding rate merge.

Every calculation at row t strictly depends ONLY on bars 0..t (zero look-ahead bias).
"""

from __future__ import annotations

import numpy as np
import pandas as pd

REQUIRED_OHLCV_COLUMNS = ("open", "high", "low", "close", "volume")

# Base stationary model feature columns (preserved for backward compatibility).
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

# Extended causal analysis feature columns adding MACD, VWAP, ATR z-score, Volume Profile & Funding.
ANALYSIS_FEATURE_COLUMNS: tuple[str, ...] = FEATURE_COLUMNS + (
    "close_to_ema_50",
    "macd_hist_pct",
    "close_to_vwap",
    "close_to_vwap_24h",
    "atr_zscore_72",
    "close_to_vp_poc",
    "vp_position_in_va",
    "funding_rate_8h",
)


def _compute_causal_volume_profile(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    volume: np.ndarray,
    window: int = 72,
    bins: int = 16,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Causal rolling Volume Profile returning (poc, vah, val) using strictly bars [i-window+1..i]."""
    n = len(close)
    poc = np.full(n, np.nan, dtype=float)
    vah = np.full(n, np.nan, dtype=float)
    val = np.full(n, np.nan, dtype=float)
    if n < window:
        return poc, vah, val

    tp = (high + low + close) / 3.0
    for i in range(window - 1, n):
        start = i - window + 1
        w_tp = tp[start : i + 1]
        w_vol = volume[start : i + 1]
        lo = float(np.min(w_tp))
        hi = float(np.max(w_tp))
        tot_vol = float(np.sum(w_vol))
        if tot_vol <= 0.0 or hi <= lo:
            poc[i] = close[i]
            vah[i] = close[i]
            val[i] = close[i]
            continue

        hist, edges = np.histogram(w_tp, bins=bins, range=(lo, hi), weights=w_vol)
        centers = 0.5 * (edges[:-1] + edges[1:])
        poc_idx = int(np.argmax(hist))
        poc[i] = float(centers[poc_idx])

        # Expand outward from POC bin until 70% of window volume is enclosed (Value Area).
        target_vol = 0.70 * tot_vol
        acc = float(hist[poc_idx])
        left_idx = poc_idx
        right_idx = poc_idx
        while acc < target_vol and (left_idx > 0 or right_idx < bins - 1):
            left_v = float(hist[left_idx - 1]) if left_idx > 0 else -1.0
            right_v = float(hist[right_idx + 1]) if right_idx < bins - 1 else -1.0
            if right_v >= left_v and right_idx < bins - 1:
                right_idx += 1
                acc += right_v
            elif left_idx > 0:
                left_idx -= 1
                acc += left_v
            else:
                break

        val[i] = float(edges[left_idx])
        vah[i] = float(edges[right_idx + 1])

    return poc, vah, val


def compute_indicators(
    df: pd.DataFrame,
    funding_df: pd.DataFrame | None = None,
    compute_volume_profile: bool = True,
) -> pd.DataFrame:
    """Compute strictly causal returns, SMA/EMA, MACD, VWAP, RSI, ATR, volume, volume profile, and funding.

    Expects `df` sorted chronologically ascending by `open_time` (if present).
    Does not mutate input DataFrame. Never backfills NaNs from future bars.
    """
    missing = [c for c in REQUIRED_OHLCV_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(f"Missing required OHLCV columns: {missing}")

    out = df.copy()
    if "open_time" in out.columns:
        out["open_time"] = pd.to_datetime(out["open_time"], utc=True)
        out = out.sort_values("open_time").reset_index(drop=True)
    if "close_time" in out.columns:
        out["close_time"] = pd.to_datetime(out["close_time"], utc=True)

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
    out["ema_50"] = close.ewm(span=50, adjust=False, min_periods=50).mean()
    out["ema_200"] = close.ewm(span=200, adjust=False, min_periods=200).mean()

    out["close_to_sma_10"] = (close / out["sma_10"]) - 1.0
    out["close_to_sma_20"] = (close / out["sma_20"]) - 1.0
    out["close_to_sma_50"] = (close / out["sma_50"]) - 1.0
    out["close_to_ema_50"] = (close / out["ema_50"]) - 1.0
    out["close_to_ema_200"] = (close / out["ema_200"]) - 1.0
    out["sma_10_50_ratio"] = (out["sma_10"] / out["sma_50"]) - 1.0
    out["ema_12_26_diff"] = (out["ema_12"] - out["ema_26"]) / close

    # 3. MACD (12, 26, 9) (causal)
    macd_line = out["ema_12"] - out["ema_26"]
    macd_signal = macd_line.ewm(span=9, adjust=False, min_periods=9).mean()
    macd_hist = macd_line - macd_signal
    out["macd_line"] = macd_line
    out["macd_signal"] = macd_signal
    out["macd_hist"] = macd_hist
    out["macd_hist_pct"] = macd_hist / close

    # 4. VWAP: UTC daily-session cumulative VWAP + rolling 24h VWAP (causal)
    typical_price = (high + low + close) / 3.0
    tp_vol = typical_price * volume
    if "open_time" in out.columns:
        utc_day = out["open_time"].dt.floor("D")
        cum_tp_vol = tp_vol.groupby(utc_day).cumsum()
        cum_vol = volume.groupby(utc_day).cumsum()
    else:
        cum_tp_vol = tp_vol.cumsum()
        cum_vol = volume.cumsum()
    out["vwap_session"] = (cum_tp_vol / cum_vol.replace(0.0, np.nan)).fillna(typical_price)
    out["close_to_vwap"] = (close / out["vwap_session"]) - 1.0

    roll24_tpv = tp_vol.rolling(window=24, min_periods=24).sum()
    roll24_vol = volume.rolling(window=24, min_periods=24).sum()
    out["vwap_24h"] = roll24_tpv / roll24_vol.replace(0.0, np.nan)
    out["close_to_vwap_24h"] = (close / out["vwap_24h"]) - 1.0

    # 5. Wilder RSI(14) (causal)
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / 14.0, adjust=False, min_periods=14).mean()
    avg_loss = loss.ewm(alpha=1.0 / 14.0, adjust=False, min_periods=14).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    rsi = np.where((avg_loss == 0.0) & (avg_gain > 0.0), 100.0, rsi)
    rsi = np.where((avg_loss == 0.0) & (avg_gain == 0.0), 50.0, rsi)
    out["rsi_14"] = pd.Series(rsi, index=out.index).where(avg_gain.notna())

    # 6. Wilder ATR(14) + volatility z-score (causal)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    out["atr_14"] = tr.ewm(alpha=1.0 / 14.0, adjust=False, min_periods=14).mean()
    out["atr_pct_14"] = out["atr_14"] / close
    atr_mean_72 = out["atr_pct_14"].rolling(window=72, min_periods=24).mean()
    atr_std_72 = out["atr_pct_14"].rolling(window=72, min_periods=24).std(ddof=0)
    out["atr_zscore_72"] = (
        (out["atr_pct_14"] - atr_mean_72) / atr_std_72.replace(0.0, np.nan)
    ).fillna(0.0).where(atr_mean_72.notna())

    # 7. Volume features (causal)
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

    # 8. Causal rolling Volume Profile (trailing 72 bars -> POC, VAH, VAL)
    if compute_volume_profile:
        poc, vah, val = _compute_causal_volume_profile(
            high.to_numpy(), low.to_numpy(), close.to_numpy(), volume.to_numpy(), window=72, bins=16
        )
        out["vp_poc"] = poc
        out["vp_vah"] = vah
        out["vp_val"] = val
        out["close_to_vp_poc"] = (close - out["vp_poc"]) / close
        va_width = (out["vp_vah"] - out["vp_val"]).replace(0.0, np.nan)
        out["vp_position_in_va"] = ((close - out["vp_val"]) / va_width).clip(-1.0, 2.0)

    # 9. Causal funding rate backward-merge (funding_time <= close_time)
    if funding_df is not None and len(funding_df) > 0 and "open_time" in out.columns:
        f_df = funding_df[["funding_time", "funding_rate"]].copy()
        f_df["funding_time"] = pd.to_datetime(f_df["funding_time"], utc=True)
        f_df = f_df.sort_values("funding_time").drop_duplicates(subset=["funding_time"])
        f_df["funding_rate_24h_sum"] = f_df["funding_rate"].rolling(3, min_periods=1).sum()
        merge_key = "close_time" if "close_time" in out.columns else "open_time"
        merged = pd.merge_asof(
            out[[merge_key]].sort_values(merge_key),
            f_df.rename(columns={"funding_rate": "funding_rate_8h"}),
            left_on=merge_key,
            right_on="funding_time",
            direction="backward",
        )
        # Fill bars strictly BEFORE the earliest historical funding record with neutral 1bp baseline (zero lookahead).
        out["funding_rate_8h"] = pd.Series(merged["funding_rate_8h"].to_numpy(), index=out.index).fillna(0.0001)
        out["funding_rate_24h_sum"] = pd.Series(
            merged["funding_rate_24h_sum"].to_numpy(), index=out.index
        ).fillna(0.0003)
    elif "funding_rate_8h" not in out.columns:
        out["funding_rate_8h"] = 0.0001
        out["funding_rate_24h_sum"] = 0.0003

    return out
