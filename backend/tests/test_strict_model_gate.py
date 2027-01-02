"""Tests for the stricter user-approved Model Approval Gate:
- Real Binance public history only (demo/synthetic data cannot pass)
- >= 90 calendar days out-of-sample
- >= 100 trades (multi-coin) / >= 60 trades (single-coin)
- Profit Factor >= 1.25 net of costs
- Annualized Sharpe in [0.80, 3.50] and positive deflated Sharpe
- OOS Max Drawdown <= 15%
- Positive expectancy per trade >= +0.10% net
- 1.5x cost stress test net-positive (> 0%) and PF >= 1.10
- Beats Buy-and-Hold & MA crossover baselines
- Demotes existing weak active models (e.g. PF 1.01, Sharpe 0.37) to AI signal-only
- Confirms Experimental fallback behavior vs AI auto_demo / signal_only.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from sqlalchemy.orm import Session

from app.collector.real_market_history import (
    REAL_BINANCE_HISTORY_SOURCE,
    ensure_real_binance_history_in_db,
)
from app.db.models import BotState, ModelVersion
from app.retraining.service import demote_invalid_active_models
from app.safety import (
    EXECUTION_MODE_AUTO_DEMO,
    EXECUTION_MODE_SIGNAL_ONLY,
    MARKET_TYPE_FUTURES,
)
from app.scanner.all_coin import (
    ALL_MARKET_AI_SYMBOL,
    ALL_MARKET_AI_TIMEFRAME,
    is_model_valid_for_active,
)


def _passing_metrics(multi_coin: bool = True) -> dict:
    return {
        "data_source": REAL_BINANCE_HISTORY_SOURCE,
        "total_return_pct": 0.18,
        "profit_factor": 1.42,
        "sharpe": 1.45,
        "deflated_sharpe": 1.05,
        "max_drawdown_pct": 0.08,
        "expectancy_pct": 0.0022,
        "stress_1_5x_return_pct": 0.09,
        "stress_1_5x_profit_factor": 1.22,
        "oos_trades": 120 if multi_coin else 75,
        "coins_trained": 8 if multi_coin else 1,
        "beats_buy_and_hold": True,
        "beats_ma_crossover": True,
        "execution_lag_verified": True,
        "non_overlapping_verified": True,
        "bad_demo_bar_ratio": 0.0,
    }


def test_stricter_model_gate_enforces_every_approved_threshold() -> None:
    now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
    val_start_95d = now - timedelta(days=95)

    # 1. Valid multi-coin model on real Binance history with >= 90d OOS PASSES
    ok, reasons = is_model_valid_for_active(
        _passing_metrics(multi_coin=True),
        val_start=val_start_95d,
        val_end=now,
        expected_timeframe="30m",
        model_timeframe="30m",
        multi_coin=True,
    )
    assert ok is True
    assert reasons == []

    # 2. Valid single-coin model (>= 60 trades, >= 90d OOS, real data) PASSES
    ok_s, reasons_s = is_model_valid_for_active(
        _passing_metrics(multi_coin=False),
        val_start=val_start_95d,
        val_end=now,
        expected_timeframe="1h",
        model_timeframe="1h",
        multi_coin=False,
    )
    assert ok_s is True
    assert reasons_s == []

    # 3. Every single stricter threshold MUST reject when violated (never lowered!)
    failure_cases = [
        ("non_real_data", {"data_source": "binance_demo_futures"}, val_start_95d, True, "real public Binance"),
        ("short_oos_89d", {}, now - timedelta(days=89), True, "90d"),
        ("low_trades_multi", {"oos_trades": 99}, val_start_95d, True, "100"),
        ("low_trades_single", {"oos_trades": 59, "coins_trained": 1}, val_start_95d, False, "60"),
        ("weak_pf", {"profit_factor": 1.24}, val_start_95d, True, "1.25"),
        ("weak_sharpe", {"sharpe": 0.79}, val_start_95d, True, "0.80"),
        ("inflated_sharpe", {"sharpe": 3.51}, val_start_95d, True, "3.5"),
        ("non_pos_deflated", {"deflated_sharpe": 0.0}, val_start_95d, True, "deflated Sharpe"),
        ("high_dd", {"max_drawdown_pct": 0.16}, val_start_95d, True, "15%"),
        ("low_expectancy", {"expectancy_pct": 0.0005}, val_start_95d, True, "expectancy"),
        ("fail_stress_ret", {"stress_1_5x_return_pct": -0.01}, val_start_95d, True, "1.5x cost stress"),
        ("fail_stress_pf", {"stress_1_5x_profit_factor": 1.09}, val_start_95d, True, "1.5x cost stress"),
        ("lose_bh", {"beats_buy_and_hold": False}, val_start_95d, True, "Buy-and-Hold"),
        ("lose_ma", {"beats_ma_crossover": False}, val_start_95d, True, "MA crossover"),
    ]
    for label, patch, vs, is_multi, expected_substr in failure_cases:
        m = {**_passing_metrics(multi_coin=is_multi), **patch}
        passed, r = is_model_valid_for_active(
            m, val_start=vs, val_end=now, multi_coin=is_multi
        )
        assert passed is False, f"Case {label} should have been rejected!"
        assert any(expected_substr.lower() in x.lower() for x in r), (
            f"Case {label}: expected {expected_substr!r} in {r}"
        )


def test_demote_invalid_active_models_demotes_weak_pf101_sharpe037_to_signal_only(
    migrated_db, tmp_path: Path
) -> None:
    """Exact live EC2 weak model (PF 1.01, Sharpe 0.37, +0.17%, demo data, short OOS)
    MUST be demoted from ACTIVE -> invalid and its auto_demo bot forced back to signal_only."""
    now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
    fake_art = tmp_path / "model.txt"
    fake_art.write_text("placeholder", encoding="utf-8")

    with Session(migrated_db) as s:
        weak_mv = ModelVersion(
            symbol=ALL_MARKET_AI_SYMBOL,
            market_type=MARKET_TYPE_FUTURES,
            timeframe=ALL_MARKET_AI_TIMEFRAME,
            version_tag="v20270102T073706Z_allcoin_9defbd",
            artifact_path=str(fake_art),
            train_start=now - timedelta(days=20),
            train_end=now - timedelta(days=10),
            val_start=now - timedelta(days=10),
            val_end=now,
            metrics_json={
                "total_return_pct": 0.0017,
                "profit_factor": 1.01,
                "sharpe": 0.37,
                "max_drawdown_pct": 0.04,
                "oos_trades": 45,
                "coins_trained": 12,
                "data_source": "binance_demo_futures",
                "execution_lag_verified": True,
                "non_overlapping_verified": True,
            },
            baseline_comparison_json={},
            status="active",
            approved_for_auto=True,
        )
        s.add(weak_mv)
        s.flush()

        bot = BotState(
            symbol=ALL_MARKET_AI_SYMBOL,
            market_type=MARKET_TYPE_FUTURES,
            leverage=2,
            leverage_mode="auto",
            margin_mode="isolated",
            position_mode="one_way",
            execution_mode=EXECUTION_MODE_AUTO_DEMO,
            running=True,
            active_model_id=weak_mv.id,
        )
        s.add(bot)
        s.commit()

        demoted = demote_invalid_active_models(s)
        assert len(demoted) == 1
        assert demoted[0]["version_tag"] == "v20270102T073706Z_allcoin_9defbd"
        assert demoted[0]["demoted_to_signal_only"] is True

        s.refresh(weak_mv)
        s.refresh(bot)
        assert weak_mv.status == "invalid"
        assert weak_mv.approved_for_auto is False
        assert bot.active_model_id is None
        assert bot.execution_mode == EXECUTION_MODE_SIGNAL_ONLY


def test_real_binance_history_fetcher_uses_public_readonly_endpoint_and_tags_source(
    migrated_db,
) -> None:
    """ensure_real_binance_history_in_db fetches read-only real Binance public klines and
    stores them strictly with source='binance_real_public_history'."""
    now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
    seen_urls: list[str] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        seen_urls.append(str(req.url))
        if "fundingRate" in str(req.url):
            return httpx.Response(200, json=[])
        # Return 10 real-shaped closed 1h bars
        rows = []
        base_dt = now - timedelta(hours=12)
        for i in range(10):
            ot = int((base_dt + timedelta(hours=i)).timestamp() * 1000)
            ct = int((base_dt + timedelta(hours=i + 1)).timestamp() * 1000) - 1
            rows.append([ot, "65000", "65200", "64900", "65100", "123.4", ct])
        return httpx.Response(200, json=rows)

    with Session(migrated_db) as s:
        with httpx.Client(transport=httpx.MockTransport(_handler)) as mock_http:
            res = ensure_real_binance_history_in_db(
                session=s,
                symbols=["BTCUSDT"],
                market_type=MARKET_TYPE_FUTURES,
                timeframe="1h",
                min_days=1,
                now_utc=now,
                client=mock_http,
            )
        assert res["BTCUSDT"] == 10
        assert any("https://fapi.binance.com/fapi/v1/klines" in u for u in seen_urls)
        assert not any("demo-fapi.binance.com" in u for u in seen_urls)
