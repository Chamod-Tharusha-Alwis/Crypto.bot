"""Tests for Step 0: Foundation, demo-only locks, futures/spot constraints, Alembic schema, and /health."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import BotState, Candle, FundingRate, Trade
from app.db.session import build_engine
from app.main import create_app
from app.safety import (
    FUTURES_DEFAULT_LEVERAGE,
    FUTURES_MAX_LEVERAGE,
    MARKET_TYPE_FUTURES,
    MARKET_TYPE_SPOT,
    MT5_ACCOUNT_TRADE_MODE_DEMO,
    REAL_MONEY_ENABLED,
    SafetyViolationError,
    assert_binance_demo_url,
    assert_entry_side_allowed,
    assert_market_config,
    assert_mt5_demo_account,
    assert_paper_demo_mode,
    assert_stop_before_liquidation,
    estimate_isolated_liquidation_price,
)


def test_real_money_constant_is_false() -> None:
    assert REAL_MONEY_ENABLED is False
    assert FUTURES_DEFAULT_LEVERAGE == 2
    assert FUTURES_MAX_LEVERAGE == 20


@pytest.mark.parametrize("bad_mode", ["live", "mainnet", "production", "real", "", None])
def test_safety_rejects_non_demo_modes(bad_mode: str | None) -> None:
    with pytest.raises(SafetyViolationError):
        assert_paper_demo_mode(bad_mode)


def test_settings_defaults_and_rejects_unsafe_overrides() -> None:
    s = Settings()
    assert s.binance_market_type == MARKET_TYPE_FUTURES
    assert s.binance_futures_leverage == 2
    assert s.binance_futures_margin_mode == "isolated"
    assert s.binance_futures_position_mode == "one_way"

    with pytest.raises(SafetyViolationError):
        Settings(TRADING_MODE="live")
    with pytest.raises(SafetyViolationError):
        Settings(BINANCE_FUTURES_LEVERAGE=21)
    with pytest.raises(SafetyViolationError):
        Settings(BINANCE_FUTURES_MARGIN_MODE="cross")
    with pytest.raises(SafetyViolationError):
        Settings(BINANCE_FUTURES_POSITION_MODE="hedge")


@pytest.mark.parametrize(
    "good_url",
    [
        "https://demo-fapi.binance.com/fapi/v1",
        "https://demo-api.binance.com/api/v3",
    ],
)
def test_binance_demo_url_allowed(good_url: str) -> None:
    assert_binance_demo_url(good_url)


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://api.binance.com/api/v3",
        "https://fapi.binance.com/fapi/v1",
        "https://dapi.binance.com/dapi/v1",
        "https://api.binance.us/api/v3",
        "https://testnet.binance.vision/api",
        "https://testnet.binancefuture.com/fapi/v1",
        "https://evil.example.com/api",
        "not-a-url",
    ],
)
def test_binance_live_legacy_or_unknown_url_blocked(bad_url: str) -> None:
    with pytest.raises(SafetyViolationError):
        assert_binance_demo_url(bad_url)


def test_mt5_account_mode_guard() -> None:
    assert_mt5_demo_account(MT5_ACCOUNT_TRADE_MODE_DEMO)
    for bad_mode in (1, 2, -1, None):  # 1=CONTEST, 2=REAL
        with pytest.raises(SafetyViolationError):
            assert_mt5_demo_account(bad_mode)


def test_market_config_and_entry_side_locks() -> None:
    # Valid futures (1x..20x, isolated, one_way, long & short)
    for lev in (1, 2, 5, 10, 20):
        assert_market_config(MARKET_TYPE_FUTURES, lev, "isolated", "one_way")
    assert_entry_side_allowed(MARKET_TYPE_FUTURES, "long")
    assert_entry_side_allowed(MARKET_TYPE_FUTURES, "short")

    # Invalid futures configs
    with pytest.raises(SafetyViolationError):
        assert_market_config(MARKET_TYPE_FUTURES, 21, "isolated", "one_way")
    with pytest.raises(SafetyViolationError):
        assert_market_config(MARKET_TYPE_FUTURES, 0, "isolated", "one_way")
    with pytest.raises(SafetyViolationError):
        assert_market_config(MARKET_TYPE_FUTURES, 2, "cross", "one_way")
    with pytest.raises(SafetyViolationError):
        assert_market_config(MARKET_TYPE_FUTURES, 2, "isolated", "hedge")

    # Valid spot (1x, cash, one_way, long only)
    assert_market_config(MARKET_TYPE_SPOT, 1, "cash", "one_way")
    assert_entry_side_allowed(MARKET_TYPE_SPOT, "long")

    # Invalid spot configs
    with pytest.raises(SafetyViolationError):
        assert_market_config(MARKET_TYPE_SPOT, 2, "cash", "one_way")
    with pytest.raises(SafetyViolationError):
        assert_market_config(MARKET_TYPE_SPOT, 1, "isolated", "one_way")
    with pytest.raises(SafetyViolationError):
        assert_entry_side_allowed(MARKET_TYPE_SPOT, "short")


def test_stop_loss_must_be_well_before_liquidation() -> None:
    # Long 2x at 100.0 -> liq = 100 * (1 - 0.5 + 0.004) = 50.4
    liq_long = estimate_isolated_liquidation_price("long", 100.0, leverage=2)
    assert pytest.approx(liq_long, rel=1e-6) == 50.4
    assert assert_stop_before_liquidation("long", 100.0, 95.0, leverage=2) == pytest.approx(50.4)

    # Too close to liquidation (> 50% of distance to liq) or beyond liq or wrong side
    for bad_sl in (70.0, 50.4, 45.0, 100.0, 105.0, 0.0, -5.0):
        with pytest.raises(SafetyViolationError):
            assert_stop_before_liquidation("long", 100.0, bad_sl, leverage=2)

    # Short 3x at 100.0 -> liq = 100 * (1 + 1/3 - 0.004) = 132.9333...
    liq_short = estimate_isolated_liquidation_price("short", 100.0, leverage=3)
    assert pytest.approx(liq_short, rel=1e-4) == 132.9333
    assert assert_stop_before_liquidation("short", 100.0, 105.0, leverage=3) == pytest.approx(
        liq_short
    )

    for bad_sl in (120.0, 132.9333, 140.0, 100.0, 95.0):
        with pytest.raises(SafetyViolationError):
            assert_stop_before_liquidation("short", 100.0, bad_sl, leverage=3)


def test_alembic_migrations_and_db_safety_constraints(tmp_path: Path) -> None:
    db_url = os.environ.get("TEST_DATABASE_URL")
    if not db_url:
        db_file = tmp_path / "test_schema.sqlite"
        db_url = f"sqlite:///{db_file.as_posix()}"

    backend_dir = Path(__file__).resolve().parents[1]
    alembic_cfg = Config(str(backend_dir / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    alembic_cfg.set_main_option("sqlalchemy.url", db_url)

    command.downgrade(alembic_cfg, "base")
    command.upgrade(alembic_cfg, "head")

    engine = build_engine(db_url)
    tables = set(inspect(engine).get_table_names())
    expected_tables = {
        "candles",
        "funding_rates",
        "data_quality_logs",
        "model_versions",
        "trades",
        "equity_snapshots",
        "bot_state",
        "users",
        "system_logs",
        "alerts",
    }
    assert expected_tables.issubset(tables)

    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(hours=1)

    with Session(engine) as session:
        # 1. Composite PK on candles blocks duplicates AND separates spot vs futures.
        session.add(
            Candle(
                symbol="BTCUSDT",
                market_type="usdtm_futures",
                timeframe="1h",
                open_time=t0,
                close_time=t1,
                open=90000.0,
                high=90500.0,
                low=89800.0,
                close=90200.0,
                volume=123.4,
                source="binance_demo_futures",
            )
        )
        # Same symbol/timeframe/open_time in spot is allowed and kept separate.
        session.add(
            Candle(
                symbol="BTCUSDT",
                market_type="spot",
                timeframe="1h",
                open_time=t0,
                close_time=t1,
                open=90010.0,
                high=90510.0,
                low=89810.0,
                close=90210.0,
                volume=45.6,
                source="binance_demo_spot",
            )
        )
        session.commit()
        session.add(
            Candle(
                symbol="BTCUSDT",
                market_type="usdtm_futures",
                timeframe="1h",
                open_time=t0,
                close_time=t1,
                open=90000.0,
                high=90500.0,
                low=89800.0,
                close=90200.0,
                volume=123.4,
                source="binance_demo_futures",
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()

        # 2. Composite PK on funding_rates blocks duplicates.
        session.add(
            FundingRate(
                symbol="BTCUSDT",
                funding_time=t0,
                funding_rate=0.0001,
                mark_price=90000.0,
                source="binance_public_futures",
            )
        )
        session.commit()
        session.add(
            FundingRate(
                symbol="BTCUSDT",
                funding_time=t0,
                funding_rate=0.0001,
                mark_price=90000.0,
                source="binance_public_futures",
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()

        # 3. Valid futures + spot BotState rows succeed.
        session.add(
            BotState(
                symbol="BTCUSDT",
                market_type="usdtm_futures",
                leverage=2,
                margin_mode="isolated",
                position_mode="one_way",
            )
        )
        session.add(
            BotState(
                symbol="BTCUSDT_SPOT",
                market_type="spot",
                leverage=1,
                margin_mode="cash",
                position_mode="one_way",
            )
        )
        session.commit()

        # 4. DB check constraints reject >20x leverage, cross margin, hedge mode, and leveraged spot.
        bad_states = [
            BotState(
                symbol="BAD_LEV21",
                market_type="usdtm_futures",
                leverage=21,
                margin_mode="isolated",
                position_mode="one_way",
            ),
            BotState(
                symbol="BAD_CROSS",
                market_type="usdtm_futures",
                leverage=2,
                margin_mode="cross",
                position_mode="one_way",
            ),
            BotState(
                symbol="BAD_HEDGE",
                market_type="usdtm_futures",
                leverage=2,
                margin_mode="isolated",
                position_mode="hedge",
            ),
            BotState(
                symbol="BAD_SPOT_LEV",
                market_type="spot",
                leverage=2,
                margin_mode="cash",
                position_mode="one_way",
            ),
        ]
        for bad in bad_states:
            session.add(bad)
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()

        # 5. DB check constraints on trades reject spot short and 4x futures.
        session.add(
            Trade(
                symbol="BTCUSDT",
                broker="binance_demo",
                market_type="spot",
                leverage=1,
                margin_mode="cash",
                side="short",
                qty=0.01,
                entry_price=90000.0,
                stop_loss=92000.0,
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()

        session.add(
            Trade(
                symbol="BTCUSDT",
                broker="binance_demo",
                market_type="usdtm_futures",
                leverage=21,
                margin_mode="isolated",
                side="short",
                qty=0.01,
                entry_price=90000.0,
                stop_loss=92000.0,
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()

    command.downgrade(alembic_cfg, "base")
    assert expected_tables.isdisjoint(set(inspect(engine).get_table_names()))
    engine.dispose()


def test_health_endpoint_reports_updated_demo_futures_defaults() -> None:
    app = create_app()
    with TestClient(app) as client:
        resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["mode"] == "paper_demo"
    assert body["real_money_enabled"] is False
    assert body["default_timeframe"] == "1h"
    assert body["default_market_type"] == "usdtm_futures"
    assert body["futures_default_leverage"] == 2
    assert body["futures_max_leverage"] == 20
    assert body["margin_mode"] == "isolated"
    assert body["position_mode"] == "one_way"
    assert body["risk_per_trade_pct"] == 0.01
    assert body["daily_loss_limit_pct"] == 0.03
    assert body["allowed_binance_demo_hosts"] == [
        "demo-api.binance.com",
        "demo-fapi.binance.com",
    ]
    assert body["mt5_bridge_type"] == "mql5_ea_demo_only"
