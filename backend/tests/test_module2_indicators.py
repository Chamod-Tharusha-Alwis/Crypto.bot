"""Tests for Module 2: Indicator math, warmup NaNs, and strict prefix-invariance (zero look-ahead)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest
from sqlalchemy.orm import Session

from app.collector.schemas import CandleRecord
from app.collector.service import ingest_candles, load_candles_df
from app.indicators.engine import FEATURE_COLUMNS, compute_indicators
from app.safety import MARKET_TYPE_FUTURES


def _synthetic_ohlcv(n: int = 160, seed: int = 42) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    returns = rng.normal(0.0005, 0.01, size=n)
    close = 50000.0 * np.exp(np.cumsum(returns))
    open_ = np.roll(close, 1)
    open_[0] = 50000.0
    spread = np.abs(rng.normal(0.003, 0.002, size=n))
    high = np.maximum(open_, close) * (1.0 + spread)
    low = np.minimum(open_, close) * (1.0 - spread)
    volume = rng.uniform(50.0, 500.0, size=n)
    return pd.DataFrame(
        {
            "open_time": [t0 + timedelta(hours=i) for i in range(n)],
            "close_time": [t0 + timedelta(hours=i + 1) for i in range(n)],
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
        }
    )


def test_indicator_math_accuracy_and_bounds() -> None:
    df = _synthetic_ohlcv(120)
    feat = compute_indicators(df)

    # Exact return & SMA spot check at row 60
    assert feat.loc[60, "ret_1"] == pytest.approx(
        (df.loc[60, "close"] - df.loc[59, "close"]) / df.loc[59, "close"]
    )
    assert feat.loc[60, "sma_10"] == pytest.approx(df.loc[51:60, "close"].mean())
    assert feat.loc[60, "sma_50"] == pytest.approx(df.loc[11:60, "close"].mean())
    assert feat.loc[60, "vol_ratio_20"] == pytest.approx(
        df.loc[60, "volume"] / df.loc[41:60, "volume"].mean()
    )

    # Warmup rows must remain NaN (no backward fill from future)
    assert pd.isna(feat.loc[0, "ret_1"])
    assert pd.isna(feat.loc[48, "sma_50"])
    assert pd.notna(feat.loc[49, "sma_50"])

    # Post-warmup features have no NaNs or infinities, RSI in [0, 100], ATR > 0
    post = feat.iloc[55:]
    for col in FEATURE_COLUMNS:
        assert post[col].notna().all(), f"NaN in {col}"
        assert np.isfinite(post[col]).all(), f"Non-finite in {col}"
    assert ((post["rsi_14"] >= 0.0) & (post["rsi_14"] <= 100.0)).all()
    assert (post["atr_14"] > 0.0).all()


def test_strict_prefix_invariance_proves_zero_lookahead_bias() -> None:
    """Computing features on df[:k] MUST equal df[:N] at row k-1, even if future rows explode."""
    df_full = _synthetic_ohlcv(160, seed=7)
    feat_full = compute_indicators(df_full)

    # Wildly perturb future prices/volumes after cutoff k and verify row k-1 is bit-identical.
    for k in (60, 90, 130):
        df_prefix = df_full.iloc[:k].copy()
        feat_prefix = compute_indicators(df_prefix)

        df_perturbed_future = df_full.copy()
        df_perturbed_future.loc[k:, ["open", "high", "low", "close", "volume"]] *= 100.0
        feat_perturbed = compute_indicators(df_perturbed_future)

        for col in FEATURE_COLUMNS + ("sma_10", "sma_20", "sma_50", "ema_12", "ema_26", "atr_14"):
            v_full = feat_full.loc[k - 1, col]
            v_pref = feat_prefix.loc[k - 1, col]
            v_pert = feat_perturbed.loc[k - 1, col]
            assert v_pref == pytest.approx(v_full, abs=1e-12, rel=1e-12), f"Lookahead in {col} at k={k}"
            assert v_pert == pytest.approx(v_full, abs=1e-12, rel=1e-12), f"Future leak in {col} at k={k}"


def test_indicators_from_postgres_candles(migrated_db) -> None:
    df = _synthetic_ohlcv(80, seed=99)
    now = datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc)
    records = [
        CandleRecord(
            symbol="BTCUSDT",
            market_type=MARKET_TYPE_FUTURES,
            timeframe="1h",
            open_time=row["open_time"],
            close_time=row["close_time"],
            open=float(row["open"]),
            high=float(row["high"]),
            low=float(row["low"]),
            close=float(row["close"]),
            volume=float(row["volume"]),
            source="binance_demo_futures",
        )
        for _, row in df.iterrows()
    ]
    with Session(migrated_db) as session:
        ingest_candles(
            session, records, "BTCUSDT", MARKET_TYPE_FUTURES, "1h", "binance_demo_futures", now_utc=now
        )
        loaded = load_candles_df(session, "BTCUSDT", MARKET_TYPE_FUTURES, "1h")

    feat = compute_indicators(loaded)
    assert len(feat) == 80
    assert feat.iloc[55:][list(FEATURE_COLUMNS)].notna().all().all()
