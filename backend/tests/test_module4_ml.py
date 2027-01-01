"""Tests for Module 4: Purged walk-forward LightGBM, zero future leakage, honest baselines,
spot/futures model separation, and real Binance Demo data evaluation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.backtest.engine import BacktestConfig
from app.collector.binance_public import fetch_binance_funding_rates, fetch_binance_klines
from app.collector.quality import filter_closed_utc_candles
from app.ml.dataset import build_supervised_dataset, probabilities_to_signals
from app.ml.walk_forward import (
    generate_purged_walk_forward_splits,
    load_model_and_predict_latest,
    run_walk_forward_evaluation,
    save_model_artifact,
    train_lightgbm_classifier,
)
from app.safety import MARKET_TYPE_FUTURES, MARKET_TYPE_SPOT


def _synthetic_candles(n: int = 450, seed: int = 123) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    # Mild AR(1) momentum + noise so pipeline exercises realistic up/down regimes
    eps = rng.normal(0.0, 0.008, size=n)
    rets = np.zeros(n)
    for i in range(1, n):
        rets[i] = 0.15 * rets[i - 1] + eps[i]
    close = 50000.0 * np.exp(np.cumsum(rets))
    open_ = np.roll(close, 1)
    open_[0] = 50000.0
    spread = np.abs(rng.normal(0.003, 0.001, size=n))
    return pd.DataFrame(
        {
            "open_time": [t0 + timedelta(hours=i) for i in range(n)],
            "close_time": [t0 + timedelta(hours=i + 1) for i in range(n)],
            "open": open_,
            "high": np.maximum(open_, close) * (1.0 + spread),
            "low": np.minimum(open_, close) * (1.0 - spread),
            "close": close,
            "volume": rng.uniform(100.0, 1000.0, size=n),
        }
    )


def test_purged_walk_forward_splits_enforce_purge_gap() -> None:
    with pytest.raises(ValueError, match="purge_bars"):
        generate_purged_walk_forward_splits(
            n_samples=300, initial_train_size=100, test_size=40, purge_bars=2, horizon=4
        )

    splits = generate_purged_walk_forward_splits(
        n_samples=350, initial_train_size=150, test_size=50, purge_bars=5, horizon=4
    )
    assert len(splits) >= 3
    for sp in splits:
        assert sp.test_start - sp.train_end >= 5
        assert sp.train_start == 0
        assert sp.test_end <= 350


def test_zero_future_leakage_in_walk_forward_predictions() -> None:
    """Scrambling bars strictly after fold 0's test_end MUST NOT alter fold 0 predictions."""
    df_orig = _synthetic_candles(420, seed=7)
    ds_orig = build_supervised_dataset(df_orig, horizon=4)

    df_mut = df_orig.copy()
    # Mutate tail well beyond fold 0 test window (rows 290..419)
    df_mut.loc[300:, ["open", "high", "low", "close"]] *= 5.0
    ds_mut = build_supervised_dataset(df_mut, horizon=4)

    train_a = ds_orig.iloc[:150]
    test_a = ds_orig.iloc[155:205]
    train_b = ds_mut.iloc[:150]
    test_b = ds_mut.iloc[155:205]

    m_a = train_lightgbm_classifier(train_a, train_a["target"], random_state=42)
    m_b = train_lightgbm_classifier(train_b, train_b["target"], random_state=42)
    from app.indicators.engine import FEATURE_COLUMNS

    p_a = m_a.predict(test_a[list(FEATURE_COLUMNS)])
    p_b = m_b.predict(test_b[list(FEATURE_COLUMNS)])
    assert np.allclose(p_a, p_b, atol=1e-12)


def test_walk_forward_baseline_comparison_and_artifact_separation(tmp_path: Path) -> None:
    df = _synthetic_candles(450, seed=55)

    fut_cfg = BacktestConfig(symbol="BTCUSDT", market_type=MARKET_TYPE_FUTURES, leverage=2)
    spot_cfg = BacktestConfig(
        symbol="BTCUSDT", market_type=MARKET_TYPE_SPOT, leverage=1, margin_mode="cash"
    )

    rep_fut = run_walk_forward_evaluation(
        df, fut_cfg, initial_train_size=180, test_size=50, horizon=4, purge_bars=5
    )
    rep_spot = run_walk_forward_evaluation(
        df, spot_cfg, initial_train_size=180, test_size=50, horizon=4, purge_bars=5
    )

    assert rep_fut.folds >= 3
    assert rep_fut.oos_bars == rep_fut.folds * 50
    comp = rep_fut.to_comparison_dict()
    assert {"lightgbm", "buy_and_hold", "sma_crossover", "honest_assessment"}.issubset(comp.keys())

    # Spot signals NEVER emit -1
    spot_sigs = probabilities_to_signals(np.array([0.1, 0.5, 0.8]), MARKET_TYPE_SPOT, threshold=0.55)
    assert list(spot_sigs) == [0, 0, 1]
    assert all(t.side == "long" for t in rep_spot.oos_backtest.trades)

    # Save futures & spot models to separate artifact paths and verify reload & inference
    p_fut = save_model_artifact(
        rep_fut.final_model, tmp_path, "BTCUSDT", MARKET_TYPE_FUTURES, "v1_fut", comp
    )
    p_spot = save_model_artifact(
        rep_spot.final_model, tmp_path, "BTCUSDT", MARKET_TYPE_SPOT, "v1_spot", rep_spot.to_comparison_dict()
    )
    assert p_fut != p_spot
    assert "BTCUSDT_usdtm_futures" in str(p_fut)
    assert "BTCUSDT_spot" in str(p_spot)

    sig_f, prob_f = load_model_and_predict_latest(p_fut, df, MARKET_TYPE_FUTURES)
    sig_s, prob_s = load_model_and_predict_latest(p_spot, df, MARKET_TYPE_SPOT)
    assert sig_f in (-1, 0, 1) and 0.0 <= prob_f <= 1.0
    assert sig_s in (0, 1) and 0.0 <= prob_s <= 1.0


@pytest.mark.live_binance
def test_real_binance_demo_walk_forward_honest_report() -> None:
    """Real Binance Demo BTCUSDT perpetual 1h history walk-forward evaluation (honest report)."""
    raw_candles = fetch_binance_klines("BTCUSDT", MARKET_TYPE_FUTURES, "1h", limit=500)
    closed, _, _ = filter_closed_utc_candles(raw_candles)
    funding_recs = fetch_binance_funding_rates("BTCUSDT", limit=100)

    df = pd.DataFrame(
        [
            {
                "open_time": c.open_time,
                "close_time": c.close_time,
                "open": c.open,
                "high": c.high,
                "low": c.low,
                "close": c.close,
                "volume": c.volume,
            }
            for c in closed
        ]
    )
    funding_df = pd.DataFrame(
        [{"funding_time": f.funding_time, "funding_rate": f.funding_rate} for f in funding_recs]
    )

    cfg = BacktestConfig(symbol="BTCUSDT", market_type=MARKET_TYPE_FUTURES, leverage=2)
    report = run_walk_forward_evaluation(
        df,
        cfg,
        funding_df=funding_df,
        initial_train_size=220,
        test_size=50,
        horizon=4,
        purge_bars=5,
    )
    assert report.folds >= 3
    assert report.oos_bars >= 150
    # Print honest OOS comparison for visibility (never faked)
    print("\n[HONEST REAL BTCUSDT FUTURES OOS WALK-FORWARD]", report.to_comparison_dict())
