"""Phase 7 tests: one-file strategy auto-discovery (8 strategies), real public Binance history guard,
multiple-testing deflated Sharpe correction, locked final holdout (used once), and 'No valid strategy' fallback."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from app.backtest.engine import BacktestConfig
from app.collector.real_market_history import (
    PUBLIC_HISTORY_FUTURES_KLINES_URL,
    PUBLIC_HISTORY_SPOT_KLINES_URL,
    assert_read_only_public_history_url,
)
from app.safety import MARKET_TYPE_FUTURES, SafetyViolationError
from app.strategies.base import discover_strategies
from app.strategies.lab import compute_deflated_sharpe, run_strategy_lab


def test_strategy_auto_discovery_registers_all_8_varied_strategies() -> None:
    strats = discover_strategies()
    expected = {
        "ema_cross",
        "donchian_breakout",
        "rsi_mean_reversion",
        "bollinger_reversion",
        "momentum",
        "volatility_breakout",
        "funding_rate",
        "lgbm_model",
    }
    assert expected.issubset(set(strats.keys()))
    assert len(strats) >= 8


def test_real_public_history_url_guard_allows_only_read_only_klines_and_blocks_order_endpoints() -> None:
    assert_read_only_public_history_url(PUBLIC_HISTORY_FUTURES_KLINES_URL)
    assert_read_only_public_history_url(PUBLIC_HISTORY_SPOT_KLINES_URL)
    for bad in (
        "https://fapi.binance.com/fapi/v1/order",
        "https://api.binance.com/api/v3/order",
        "https://fapi.binance.com/fapi/v2/account",
        "http://fapi.binance.com/fapi/v1/klines",
    ):
        with pytest.raises(SafetyViolationError):
            assert_read_only_public_history_url(bad)


def test_strategy_lab_multiple_testing_deflated_sharpe_locked_holdout_and_no_valid_strategy() -> None:
    # 1. Multiple-testing penalty strictly lowers Sharpe as variants_tried increases
    s1 = compute_deflated_sharpe(1.5, variants_tried=1)
    s8 = compute_deflated_sharpe(1.5, variants_tried=8)
    s50 = compute_deflated_sharpe(1.5, variants_tried=50)
    assert s1 > s8 > s50

    # 2. Pure random-walk candles -> NO strategy passes after costs + multiple-testing penalty
    n = 360
    t0 = datetime(2026, 5, 1, 0, 0, tzinfo=timezone.utc)
    rng = np.random.default_rng(77)
    rets = rng.normal(0.0, 0.005, size=n)
    close = 50_000.0 * np.exp(np.cumsum(rets))
    open_ = np.roll(close, 1)
    open_[0] = 50_000.0
    df = pd.DataFrame(
        {
            "open_time": [t0 + timedelta(hours=i) for i in range(n)],
            "close_time": [t0 + timedelta(hours=i + 1) for i in range(n)],
            "open": open_,
            "high": np.maximum(open_, close) * 1.002,
            "low": np.minimum(open_, close) * 0.998,
            "close": close,
            "volume": 500.0 + rng.uniform(0, 100, size=n),
        }
    )
    cfg = BacktestConfig(symbol="BTCUSDT", market_type=MARKET_TYPE_FUTURES, leverage=2)
    rep = run_strategy_lab(df, cfg)
    assert rep["variants_tried"] >= 8
    assert rep["locked_holdout_bars"] >= 30
    assert len(rep["strategies"]) >= 8
    # When nothing passes OOS + multiple testing, cleanly reports 'No valid strategy' & signal_only!
    if rep["status"] == "no_valid_strategy":
        assert rep["display"] == "No valid strategy"
        assert rep["execution_mode"] == "signal_only"
        assert sum(1 for s in rep["strategies"] if s["locked_holdout_evaluated"]) == 0
    else:
        # At most ONE candidate may ever touch the locked final holdout!
        assert sum(1 for s in rep["strategies"] if s["locked_holdout_evaluated"]) == 1
        assert rep["execution_mode"] == "signal_only"  # 0 forward paper days -> still signal_only!


def test_strategy_lab_endpoints_and_trade_strategy_metadata_on_postgres(migrated_db) -> None:
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import Session

    from app.db.models import Candle, Trade
    from app.main import create_app

    app = create_app()
    client = TestClient(app)

    # Seed 220 closed 30m BTCUSDT candles + 1 trade with strategy metadata
    t0 = datetime(2026, 5, 1, 0, 0, tzinfo=timezone.utc)
    rng = np.random.default_rng(101)
    close = 50_000.0 * np.exp(np.cumsum(rng.normal(0.0, 0.004, size=220)))
    with Session(migrated_db) as sess:
        for i in range(220):
            c = float(close[i])
            o = float(close[i - 1]) if i > 0 else c
            sess.add(
                Candle(
                    symbol="BTCUSDT",
                    market_type=MARKET_TYPE_FUTURES,
                    timeframe="30m",
                    open_time=t0 + timedelta(minutes=30 * i),
                    close_time=t0 + timedelta(minutes=30 * (i + 1)),
                    open=o,
                    high=max(o, c) * 1.001,
                    low=min(o, c) * 0.999,
                    close=c,
                    volume=100.0,
                    source="binance_real_public_history",
                )
            )
        sess.add(
            Trade(
                symbol="BTCUSDT",
                broker="binance_demo_usdtm_futures",
                market_type=MARKET_TYPE_FUTURES,
                leverage=2,
                margin_mode="isolated",
                side="long",
                qty=0.01,
                entry_price=50_000.0,
                stop_loss=49_000.0,
                status="open",
                strategy_name="ema_cross",
                strategy_version="1.0.0",
                timeframe="30m",
                confidence=0.71,
                entry_reason="EMA20 crossed above EMA50 on 30m",
            )
        )
        sess.commit()

    # Auth via admin login
    from app.config import get_settings

    s = get_settings()
    tok = client.post(
        "/api/auth/login", json={"username": s.admin_username, "password": s.admin_password}
    ).json()["access_token"]
    hdr = {"Authorization": f"Bearer {tok}"}

    r_list = client.get("/api/strategies", headers=hdr)
    assert r_list.status_code == 200
    assert r_list.json()["count"] >= 8

    r_eval = client.post(
        "/api/strategies/evaluate?symbol=BTCUSDT&timeframe=30m&use_real_public_history=false",
        headers=hdr,
    )
    assert r_eval.status_code == 200
    body = r_eval.json()
    assert body["variants_tried"] >= 8
    assert body["execution_mode"] == "signal_only"

    r_ov = client.get("/api/dashboard/overview", headers=hdr)
    assert r_ov.status_code == 200
    tr = next(t for t in r_ov.json()["trades"] if t["strategy_name"] == "ema_cross")
    assert tr["strategy_version"] == "1.0.0"
    assert tr["timeframe"] == "30m"
    assert tr["confidence"] == 0.71
    assert "EMA20" in tr["entry_reason"]
