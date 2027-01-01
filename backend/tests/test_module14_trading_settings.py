"""Tests for Module 14: Trading Settings Page (DEMO ONLY) —
Alembic 0008 DB CHECK constraints (1-20x leverage, <=1% risk, <=3% daily/open risk, 1-5 trades),
Conservative/Balanced/Aggressive presets, 'safety limits always win' (SKIP when safe < min),
constant dollar risk across leverages, preview endpoint, immutable change history,
and strict 'apply to NEW trades only' isolation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import numpy as np
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.analysis.news import NewsFeedSnapshot, UntrustedNewsItem
from app.collector.schemas import CandleRecord
from app.collector.service import ingest_candles
from app.config import get_settings
from app.db.models import (
    BotState,
    ModelVersion,
    ScannerSignal,
    Trade,
    TradingSettings,
    TradingSettingsHistory,
)
from app.db.session import get_db
from app.execution.binance_demo import BinanceDemoExecutor
from app.main import create_app
from app.risk.dynamic_leverage import select_dynamic_leverage
from app.risk.engine import AccountState, MarketSnapshot, OrderIntent, RiskEngine, get_or_create_bot_state
from app.risk.trading_settings import (
    TRADING_PRESETS,
    get_or_create_trading_settings,
    preview_trade_with_settings,
    update_trading_settings,
)
from app.safety import (
    EXECUTION_MODE_AUTO_DEMO,
    FUTURES_MAX_LEVERAGE,
    MARKET_TYPE_FUTURES,
    SafetyViolationError,
)
from app.scanner.all_coin import ALL_MARKET_AI_SYMBOL, ScreenedCoin, run_all_market_ai_scan


def _alembic_cfg(db_url: str) -> Config:
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def test_alembic_0008_upgrade_downgrade_and_db_check_constraints(migrated_db) -> None:
    db_url = migrated_db.url.render_as_string(hide_password=False)
    cfg = _alembic_cfg(db_url)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    engine = create_engine(db_url, future=True)

    try:
        with Session(engine) as session:
            # Valid 20x BotState & conservative TradingSettings allowed
            session.add(
                BotState(
                    symbol="LEV20_OK",
                    market_type=MARKET_TYPE_FUTURES,
                    leverage=20,
                    leverage_mode="auto",
                    margin_mode="isolated",
                    position_mode="one_way",
                )
            )
            session.add(
                TradingSettings(
                    id=1,
                    preset_name="conservative",
                    min_leverage=1,
                    max_leverage=20,
                    risk_per_trade_pct=0.01,
                    daily_loss_limit_pct=0.03,
                    max_total_open_risk_pct=0.03,
                    max_open_trades=5,
                    allowed_direction="both",
                    coin_whitelist_json=[],
                    coin_blacklist_json=[],
                    min_ai_confidence=0.60,
                    min_expected_net_return_pct=0.003,
                    sl_atr_multiplier=2.0,
                    tp_rr_ratio=2.0,
                    max_hold_bars=24,
                    updated_by="test",
                )
            )
            session.commit()

            # DB CHECK constraints MUST block every unsafe TradingSettings override!
            bad_updates = [
                "UPDATE trading_settings SET max_leverage = 21 WHERE id = 1",
                "UPDATE trading_settings SET min_leverage = 8, max_leverage = 4 WHERE id = 1",
                "UPDATE trading_settings SET risk_per_trade_pct = 0.015 WHERE id = 1",
                "UPDATE trading_settings SET daily_loss_limit_pct = 0.04 WHERE id = 1",
                "UPDATE trading_settings SET max_total_open_risk_pct = 0.035 WHERE id = 1",
                "UPDATE trading_settings SET max_open_trades = 11 WHERE id = 1",
                "UPDATE trading_settings SET allowed_direction = 'yolo' WHERE id = 1",
                "UPDATE trading_settings SET min_ai_confidence = 0.40 WHERE id = 1",
                "UPDATE trading_settings SET max_hold_bars = 0 WHERE id = 1",
            ]
            for sql in bad_updates:
                with pytest.raises(IntegrityError):
                    session.execute(text(sql))
                    session.commit()
                session.rollback()

            # 21x leverage on bot_state MUST fail PostgreSQL CHECK!
            session.add(
                BotState(
                    symbol="BAD_21X",
                    market_type=MARKET_TYPE_FUTURES,
                    leverage=21,
                    leverage_mode="manual",
                    margin_mode="isolated",
                    position_mode="one_way",
                )
            )
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()

        # Downgrade to 0007 clamps 20x rows cleanly back to 5x and restores 5x CHECK
        command.downgrade(cfg, "0007_dynamic_leverage_all_coin")
        with Session(engine) as session:
            with pytest.raises(IntegrityError):
                session.execute(
                    text(
                        "INSERT INTO bot_state "
                        "(symbol, market_type, leverage, leverage_mode, margin_mode, position_mode, "
                        "execution_mode, running, kill_switch_triggered, updated_at) "
                        "VALUES ('BAD_6X_ON_0007', 'usdtm_futures', 6, 'manual', 'isolated', "
                        "'one_way', 'signal_only', false, false, NOW())"
                    )
                )
                session.commit()
            session.rollback()

        command.upgrade(cfg, "head")
    finally:
        engine.dispose()


def test_safety_limits_always_win_skip_below_min_and_constant_dollar_risk(migrated_db) -> None:
    assert FUTURES_MAX_LEVERAGE == 20

    # 1. User requests min=8x, max=15x on volatile coin (ATR 4.5% -> vol cap 2x):
    #    SAFE LEVERAGE (2x) < MIN (8x) -> MUST SKIP, NEVER RAISE TO 8x!
    r_vol = select_dynamic_leverage(
        symbol="VOLUSDT",
        stop_loss_distance_pct=0.02,
        atr_pct=0.045,
        safety_filter_decision="TRADE",
        coin_exchange_max_leverage=20,
        mmr=0.004,
        min_leverage=8,
        max_leverage=15,
    )
    assert r_vol.safe_leverage == 2
    assert r_vol.selected_leverage == 2  # NEVER raised to 8x!
    assert r_vol.skipped_below_min_leverage is True
    assert r_vol.skip_reason and "below user minimum" in r_vol.skip_reason

    # 2. Wide stop distance (12% SL -> SL ceiling 3x) with user min=5x -> SKIP, never raise!
    r_sl = select_dynamic_leverage(
        symbol="WIDESLUSDT",
        stop_loss_distance_pct=0.12,
        atr_pct=0.005,
        safety_filter_decision="TRADE",
        coin_exchange_max_leverage=50,
        mmr=0.004,
        min_leverage=5,
        max_leverage=15,
    )
    assert r_sl.safe_leverage == 3
    assert r_sl.selected_leverage == 3
    assert r_sl.skipped_below_min_leverage is True

    # 3. REDUCE safety filter forces 1x -> with user min=2x -> SKIP, never raise!
    r_red = select_dynamic_leverage(
        symbol="BTCUSDT",
        stop_loss_distance_pct=0.01,
        atr_pct=0.005,
        safety_filter_decision="REDUCE",
        coin_exchange_max_leverage=50,
        mmr=0.004,
        min_leverage=2,
        max_leverage=10,
    )
    assert r_red.safe_leverage == 1
    assert r_red.skipped_below_min_leverage is True

    # 4. Ultra-calm liquid coin (ATR 0.5%, 1.0% SL, 20x bracket) within [5x, 15x] -> ALLOWED at 15x!
    r_ok = select_dynamic_leverage(
        symbol="BTCUSDT",
        stop_loss_distance_pct=0.01,
        atr_pct=0.005,
        safety_filter_decision="TRADE",
        coin_exchange_max_leverage=20,
        mmr=0.004,
        min_leverage=5,
        max_leverage=15,
    )
    assert r_ok.safe_leverage == 15
    assert r_ok.selected_leverage == 15
    assert r_ok.skipped_below_min_leverage is False

    # 5. Leverage MUST NOT increase dollar risk: preview at 2x vs 10x vs 15x risks exact same $100!
    base_cfg = {**TRADING_PRESETS["aggressive"], "min_leverage": 1, "sl_atr_multiplier": 1.0}
    p2 = preview_trade_with_settings(
        {**base_cfg, "max_leverage": 2},
        symbol="BTCUSDT",
        side="long",
        entry_price=60_000.0,
        atr_pct=0.01,
        account_equity=10_000.0,
        coin_exchange_max_leverage=20,
        mmr=0.004,
    )
    p10 = preview_trade_with_settings(
        {**base_cfg, "max_leverage": 10},
        symbol="BTCUSDT",
        side="long",
        entry_price=60_000.0,
        atr_pct=0.01,
        account_equity=10_000.0,
        coin_exchange_max_leverage=20,
        mmr=0.004,
    )
    assert p2["selected_leverage"] == 2
    assert p10["selected_leverage"] == 10
    assert p2["max_loss_usdt"] == pytest.approx(100.0, rel=1e-3)
    assert p10["max_loss_usdt"] == pytest.approx(100.0, rel=1e-3)
    assert p10["isolated_margin_required_usdt"] < p2["isolated_margin_required_usdt"]
    assert p10["liquidation_price"] < p10["stop_loss_price"] < p10["entry_price"]


def test_trading_settings_api_presets_preview_history_and_new_trades_only(
    migrated_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADMIN_USERNAME", "operator1")
    monkeypatch.setenv("ADMIN_PASSWORD", "settings-pass-12345")
    monkeypatch.setenv("JWT_SECRET_KEY", "settings-jwt-secret-key-0123456789abcdef")
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("DISABLE_STARTUP_DB_SEED", "1")
    monkeypatch.setenv("DISABLE_STARTUP_RECONCILE", "1")
    get_settings.cache_clear()

    app = create_app()

    def _override_db():
        with Session(migrated_db) as s:
            yield s

    app.dependency_overrides[get_db] = _override_db

    try:
        with TestClient(app) as client:
            # 1. Auth required
            assert client.get("/api/settings/trading").status_code == 401
            assert client.put("/api/settings/trading", json={}).status_code == 401

            tok = client.post(
                "/api/auth/login",
                json={"username": "operator1", "password": "settings-pass-12345"},
            ).json()["access_token"]
            headers = {"Authorization": f"Bearer {tok}"}

            # 2. Default preset is Conservative
            r_get = client.get("/api/settings/trading", headers=headers)
            assert r_get.status_code == 200
            body = r_get.json()
            assert body["settings"]["preset_name"] == "conservative"
            assert body["settings"]["min_leverage"] == 1
            assert body["settings"]["max_leverage"] == 3
            assert body["settings"]["risk_per_trade_pct"] == pytest.approx(0.005)
            assert len(body["presets"]) == 3
            assert len(body["history"]) == 1

            # 3. Backend validation rejects unsafe settings
            for bad_patch in (
                {"risk_per_trade_pct": 0.02},
                {"daily_loss_limit_pct": 0.04},
                {"max_total_open_risk_pct": 0.05},
                {"max_open_trades": 11},
                {"max_leverage": 21},
                {"min_leverage": 8, "max_leverage": 4},
                {"coin_whitelist": ["BTCUSDT"], "coin_blacklist": ["BTCUSDT"]},
            ):
                bad_payload = {**TRADING_PRESETS["balanced"], **bad_patch}
                r_bad = client.put("/api/settings/trading", json=bad_payload, headers=headers)
                assert r_bad.status_code in (400, 422)

            # 4. Seed an existing OPEN trade -> settings update MUST NOT modify it!
            with Session(migrated_db) as s:
                existing_trade = Trade(
                    symbol="BTCUSDT",
                    broker="binance_demo_usdtm_futures",
                    market_type=MARKET_TYPE_FUTURES,
                    leverage=2,
                    selected_leverage=2,
                    margin_mode="isolated",
                    side="long",
                    qty=0.1,
                    entry_price=60_000.0,
                    stop_loss=58_000.0,
                    take_profit=64_000.0,
                    risk_pct=0.005,
                    status="open",
                )
                s.add(existing_trade)
                s.commit()
                existing_id = existing_trade.id

            # 5. Update settings to custom high-min leverage + blacklist + short_only + audit note
            new_payload = {
                **TRADING_PRESETS["aggressive"],
                "preset_name": "custom",
                "min_leverage": 6,
                "max_leverage": 12,
                "allowed_direction": "short_only",
                "coin_blacklist": ["SOLUSDT"],
                "note": "Tighten direction and blacklist SOL for test",
            }
            r_put = client.put("/api/settings/trading", json=new_payload, headers=headers)
            assert r_put.status_code == 200
            saved = r_put.json()["settings"]
            assert saved["min_leverage"] == 6 and saved["max_leverage"] == 12
            assert saved["allowed_direction"] == "short_only"
            assert saved["coin_blacklist"] == ["SOLUSDT"]

            # Existing open trade untouched!
            with Session(migrated_db) as s:
                t_after = s.get(Trade, existing_id)
                assert t_after is not None
                assert t_after.leverage == 2
                assert t_after.stop_loss == pytest.approx(58_000.0)
                assert t_after.risk_pct == pytest.approx(0.005)
                assert t_after.side == "long"

            # Audit history recorded!
            r_hist = client.get("/api/settings/trading/history", headers=headers)
            assert r_hist.status_code == 200
            hist = r_hist.json()["history"]
            assert len(hist) == 2
            assert hist[0]["changed_by"] == "operator1"
            assert hist[0]["note"] == "Tighten direction and blacklist SOL for test"
            assert "min_leverage" in hist[0]["diff_summary"]

            # 6. Live preview shows SKIPPED when safe leverage < min OR direction blocked OR blacklisted
            r_prev_skip = client.post(
                "/api/settings/trading/preview",
                json={
                    "settings": new_payload,
                    "symbol": "ETHUSDT",
                    "side": "short",
                    "entry_price": 3_000.0,
                    "atr_pct": 0.045,  # high volatility -> safe lev 2x < min 6x -> SKIP!
                    "account_equity": 10_000.0,
                    "safety_filter_decision": "TRADE",
                },
                headers=headers,
            )
            assert r_prev_skip.status_code == 200
            pv = r_prev_skip.json()
            assert pv["would_skip"] is True
            assert pv["safe_leverage"] < 6
            assert pv["selected_leverage"] == pv["safe_leverage"]

            r_prev_bl = client.post(
                "/api/settings/trading/preview",
                json={
                    "settings": new_payload,
                    "symbol": "SOLUSDT",
                    "side": "short",
                    "entry_price": 150.0,
                    "atr_pct": 0.005,
                    "account_equity": 10_000.0,
                    "safety_filter_decision": "TRADE",
                },
                headers=headers,
            )
            assert r_prev_bl.status_code == 200
            assert r_prev_bl.json()["would_skip"] is True
            assert "blacklist" in (r_prev_bl.json()["skip_reason"] or "").lower()

            # 7. Verify ALL_MARKET_AI scan enforces blacklist, direction & safe<min skip rule!
            now = datetime(2026, 6, 15, 10, 0, tzinfo=timezone.utc)
            old_dt = now - timedelta(days=200)
            with Session(migrated_db) as s:
                t0 = now - timedelta(hours=100)
                for sym, base_px in (("BTCUSDT", 65_000.0), ("SOLUSDT", 150.0), ("ETHUSDT", 3_000.0)):
                    # Clear downtrend for short signal, with high ATR (~5%) on ETHUSDT
                    step = -0.002 if sym == "BTCUSDT" else -0.015
                    close = base_px * np.exp(np.arange(100) * step)
                    open_ = np.roll(close, 1)
                    open_[0] = base_px
                    wick = 1.03 if sym == "ETHUSDT" else 1.003
                    recs = [
                        CandleRecord(
                            symbol=sym,
                            market_type=MARKET_TYPE_FUTURES,
                            timeframe="1h",
                            open_time=t0 + timedelta(hours=i),
                            close_time=t0 + timedelta(hours=i + 1),
                            open=float(open_[i]),
                            high=float(max(open_[i], close[i]) * wick),
                            low=float(min(open_[i], close[i]) / wick),
                            close=float(close[i]),
                            volume=500.0,
                            source="test_settings",
                        )
                        for i in range(100)
                    ]
                    ingest_candles(s, recs, sym, MARKET_TYPE_FUTURES, "1h", "test_settings", now_utc=now + timedelta(minutes=5))

                screened = [
                    ScreenedCoin("SOLUSDT", "TRADING", 5e8, -4.0, 130.0, 130.0, 2.0, 0.0001, old_dt, True, None, 9.0),
                    ScreenedCoin("ETHUSDT", "TRADING", 1e9, -8.0, 2000.0, 2000.0, 2.0, 0.0001, old_dt, True, None, 9.5),
                ]
                calm_news = lambda: NewsFeedSnapshot(
                    fetched_at_utc=now - timedelta(minutes=5),
                    feeds_succeeded=["coindesk", "decrypt", "federal_reserve"],
                    items=[UntrustedNewsItem("coindesk", "Calm", "", now, "INFO")],
                )
                # Lower min_ai_confidence to 0.50 & min_expected_net_return to 0.0 so filters are directly tested
                update_trading_settings(
                    s,
                    {
                        **new_payload,
                        "min_ai_confidence": 0.50,
                        "min_expected_net_return_pct": 0.0,
                    },
                    changed_by="operator1",
                )
                scan = run_all_market_ai_scan(
                    session=s,
                    collect_candles=False,
                    now_utc=now,
                    news_fetcher=calm_news,
                    screened_override=(screened, screened),
                )
                actions = {row["symbol"]: row["action_taken"] for row in scan["top_signals"]}
                assert actions["SOLUSDT"] == "skipped_by_trading_settings"
                assert actions["ETHUSDT"] == "skipped_safe_leverage_below_min"
    finally:
        get_settings.cache_clear()
