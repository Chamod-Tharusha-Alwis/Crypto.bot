"""Tests for Module 13: Dynamic Per-Coin Auto-Leverage (5x global ceiling, Alembic 0007),
ALL-COIN Two-Stage AI Screener & Universal Cross-Coin LightGBM Model,
and AegisQuant Live Account/Candles/Positions/Manual-Close API Endpoints."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import numpy as np
import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.analysis.news import NewsFeedSnapshot, UntrustedNewsItem
from app.api.live_market import parse_binance_demo_futures_balance
from app.collector.schemas import CandleRecord
from app.collector.service import ingest_candles
from app.config import get_settings
from app.db.models import Alert, BotState, Candle, ScannerSignal, SystemLog, Trade
from app.db.session import get_db
from app.main import create_app
from app.observability.daily_report import build_daily_report_data, format_daily_report_text
from app.risk.dynamic_leverage import LeverageBracketCache, select_dynamic_leverage
from app.risk.engine import AccountState, MarketSnapshot, OrderIntent, RiskEngine
from app.safety import (
    FUTURES_MAX_LEVERAGE,
    MARKET_TYPE_FUTURES,
    MARKET_TYPE_SPOT,
    SafetyViolationError,
    assert_market_config,
)
from app.scanner.all_coin import (
    ALL_MARKET_AI_SYMBOL,
    ScreenedCoin,
    run_all_market_ai_scan,
    screen_all_usdtm_records,
    train_universal_cross_coin_model,
)


def _alembic_cfg(db_url: str) -> Config:
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def test_alembic_0007_upgrade_downgrade_and_5x_db_constraint(migrated_db) -> None:
    db_url = migrated_db.url.render_as_string(hide_password=False)
    cfg = _alembic_cfg(db_url)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "0007_dynamic_leverage_all_coin")
    engine = create_engine(db_url, future=True)

    try:
        with Session(engine) as session:
            # 5x futures allowed with leverage_mode='auto' (raw SQL against 0007 schema)
            session.execute(
                text(
                    "INSERT INTO bot_state "
                    "(symbol, market_type, leverage, leverage_mode, margin_mode, position_mode, "
                    "execution_mode, running, kill_switch_triggered, updated_at) "
                    "VALUES (:sym, :mt, 5, 'auto', 'isolated', 'one_way', 'signal_only', false, false, NOW())"
                ),
                {"sym": ALL_MARKET_AI_SYMBOL, "mt": MARKET_TYPE_FUTURES},
            )
            session.execute(
                text(
                    "INSERT INTO trades "
                    "(symbol, broker, market_type, leverage, selected_leverage, coin_exchange_max_leverage, "
                    "leverage_reason, margin_mode, side, qty, entry_price, stop_loss, fee, slippage, "
                    "funding_paid, liquidated, status, opened_at) "
                    "VALUES ('SOLUSDT', 'binance_demo_usdtm_futures', :mt, 5, 5, 20, "
                    "'Auto 5x (calm ATR 1.1%)', 'isolated', 'long', 10.0, 150.0, 145.0, 0.0, 0.0, 0.0, false, 'open', NOW())"
                ),
                {"mt": MARKET_TYPE_FUTURES},
            )
            session.commit()

            # 6x MUST be blocked by PostgreSQL CHECK constraints on both bot_state and trades!
            with pytest.raises(IntegrityError):
                session.execute(
                    text(
                        "INSERT INTO bot_state "
                        "(symbol, market_type, leverage, leverage_mode, margin_mode, position_mode, "
                        "execution_mode, running, kill_switch_triggered, updated_at) "
                        "VALUES ('BAD_6X', :mt, 6, 'manual', 'isolated', 'one_way', 'signal_only', false, false, NOW())"
                    ),
                    {"mt": MARKET_TYPE_FUTURES},
                )
                session.commit()
            session.rollback()

            with pytest.raises(IntegrityError):
                session.execute(
                    text(
                        "INSERT INTO trades "
                        "(symbol, broker, market_type, leverage, margin_mode, side, qty, entry_price, "
                        "stop_loss, fee, slippage, funding_paid, liquidated, status, opened_at) "
                        "VALUES ('SOLUSDT', 'binance_demo_usdtm_futures', :mt, 6, 'isolated', 'long', "
                        "1.0, 150.0, 145.0, 0.0, 0.0, 0.0, false, 'open', NOW())"
                    ),
                    {"mt": MARKET_TYPE_FUTURES},
                )
                session.commit()
            session.rollback()

        # Downgrade to 0006 clamps 5x rows safely to 3x and restores 3x constraints
        command.downgrade(cfg, "0006_safety_filter_and_runtime")
        with Session(engine) as session:
            with pytest.raises(IntegrityError):
                session.execute(
                    text(
                        "INSERT INTO bot_state "
                        "(symbol, market_type, leverage, margin_mode, position_mode, execution_mode, "
                        "running, kill_switch_triggered, updated_at) "
                        "VALUES ('BAD_4X_ON_0006', 'usdtm_futures', 4, 'isolated', 'one_way', "
                        "'signal_only', false, false, NOW())"
                    )
                )
                session.commit()
            session.rollback()

        # Re-upgrade cleanly to head
        command.upgrade(cfg, "head")
    finally:
        engine.dispose()


def test_dynamic_leverage_math_brackets_reduce_and_constant_1pct_risk(migrated_db) -> None:
    assert FUTURES_MAX_LEVERAGE == 5
    with pytest.raises(SafetyViolationError):
        assert_market_config(MARKET_TYPE_FUTURES, 6, "isolated", "one_way")

    # 1. Calm liquid coin with tight 2% SL, 20x bracket & user max_leverage=5 -> selects 5x
    r_calm = select_dynamic_leverage(
        symbol="BTCUSDT",
        stop_loss_distance_pct=0.02,
        atr_pct=0.011,
        safety_filter_decision="TRADE",
        coin_exchange_max_leverage=20,
        mmr=0.004,
        notional_usdt=5_000.0,
        max_leverage=5,
    )
    assert r_calm.selected_leverage == 5
    assert r_calm.isolated_margin_required == pytest.approx(1_000.0)

    # 2. Clamping against low-leverage altcoin bracket (2x exchange max)
    r_low_bracket = select_dynamic_leverage(
        symbol="THINALTUSDT",
        stop_loss_distance_pct=0.015,
        atr_pct=0.01,
        safety_filter_decision="TRADE",
        coin_exchange_max_leverage=2,
        mmr=0.01,
    )
    assert r_low_bracket.selected_leverage == 2
    assert r_low_bracket.coin_exchange_max_leverage == 2

    # 3. Pre-liquidation SL ceiling: floor(0.45 / (0.12 + 0.004)) = 3x
    r_wide_sl = select_dynamic_leverage(
        symbol="WIDEUSDT",
        stop_loss_distance_pct=0.12,
        atr_pct=0.01,
        safety_filter_decision="TRADE",
        coin_exchange_max_leverage=50,
        mmr=0.004,
    )
    assert r_wide_sl.sl_ceiling_leverage == 3
    assert r_wide_sl.selected_leverage == 3

    # 4. High ATR volatility caps: >4% -> 2x, >6% -> 1x
    assert select_dynamic_leverage("VOL4", 0.02, 0.045, "TRADE", 20, 0.004).selected_leverage == 2
    assert select_dynamic_leverage("VOL7", 0.02, 0.065, "TRADE", 20, 0.004).selected_leverage == 1

    # 5. REDUCE safety filter ALWAYS forces 1x!
    r_reduce = select_dynamic_leverage(
        symbol="BTCUSDT",
        stop_loss_distance_pct=0.015,
        atr_pct=0.009,
        safety_filter_decision="REDUCE",
        coin_exchange_max_leverage=50,
        mmr=0.004,
    )
    assert r_reduce.selected_leverage == 1

    # 6. Bracket cache parsing from mock CCXT fetch_leverage_tiers
    class _FakeBracketEx:
        def fetch_leverage_tiers(self):
            return {
                "ETH/USDT:USDT": [
                    {"minNotional": 0, "maxNotional": 10000, "maxLeverage": 25, "maintenanceMarginRate": 0.005},
                    {"minNotional": 10000, "maxNotional": 100000, "maxLeverage": 10, "maintenanceMarginRate": 0.01},
                ]
            }

    cache = LeverageBracketCache()
    b_small = cache.get_bracket("ETHUSDT", notional_usdt=2_000.0, exchange=_FakeBracketEx())
    b_large = cache.get_bracket("ETHUSDT", notional_usdt=25_000.0, exchange=_FakeBracketEx())
    assert b_small.max_leverage == 25 and b_small.mmr == pytest.approx(0.005)
    assert b_large.max_leverage == 10 and b_large.mmr == pytest.approx(0.01)

    # 7. Constant 1% dollar risk invariant across 1x vs 5x in RiskEngine!
    with Session(migrated_db) as session:
        engine = RiskEngine()
        d1 = engine.evaluate(
            session,
            OrderIntent("ETHUSDT", MARKET_TYPE_FUTURES, "long", 0.7),
            AccountState(equity=10_000.0, balance=10_000.0, day_start_equity=10_000.0),
            MarketSnapshot(price=2_000.0, atr_14=50.0, min_qty=0.001, qty_step=0.001),
            leverage_override=1,
        )
        d5 = engine.evaluate(
            session,
            OrderIntent("ETHUSDT", MARKET_TYPE_FUTURES, "long", 0.7),
            AccountState(equity=10_000.0, balance=10_000.0, day_start_equity=10_000.0),
            MarketSnapshot(price=2_000.0, atr_14=50.0, min_qty=0.001, qty_step=0.001),
            leverage_override=5,
        )
        assert d1.approved and d5.approved
        assert d1.leverage == 1 and d5.leverage == 5
        assert d1.qty == pytest.approx(d5.qty)
        assert d1.risk_amount == pytest.approx(100.0, rel=1e-3)
        assert d5.risk_amount == pytest.approx(100.0, rel=1e-3)


def _seed_coin(session: Session, symbol: str, now: datetime, n: int = 320, seed: int = 1) -> None:
    rng = np.random.default_rng(seed)
    t0 = now - timedelta(hours=n)
    rets = rng.normal(0.0004, 0.006, size=n)
    close = (100.0 if symbol != "BTCUSDT" else 60_000.0) * np.exp(np.cumsum(rets))
    open_ = np.roll(close, 1)
    open_[0] = close[0]
    recs = [
        CandleRecord(
            symbol=symbol,
            market_type=MARKET_TYPE_FUTURES,
            timeframe="1h",
            open_time=t0 + timedelta(hours=i),
            close_time=t0 + timedelta(hours=i + 1),
            open=float(open_[i]),
            high=float(max(open_[i], close[i]) * 1.003),
            low=float(min(open_[i], close[i]) * 0.997),
            close=float(close[i]),
            volume=500.0 + float(i % 10) * 15.0,
            source="test_seed",
        )
        for i in range(n)
    ]
    ingest_candles(session, recs, symbol, MARKET_TYPE_FUTURES, "1h", "test_seed", now_utc=now + timedelta(minutes=5))


def test_all_coin_screener_universal_model_and_daily_report_leverage(
    migrated_db, tmp_path: Path
) -> None:
    now = datetime(2026, 6, 15, 10, 0, tzinfo=timezone.utc)
    old_ms = int((now - timedelta(days=200)).timestamp() * 1000)
    new_ms = int((now - timedelta(days=5)).timestamp() * 1000)

    # 1. Stage 1 screener exclusions
    all_c, shortlist = screen_all_usdtm_records(
        exchange_symbols=[
            {"symbol": "BTCUSDT", "status": "TRADING", "contractType": "PERPETUAL", "quoteAsset": "USDT", "onboardDate": old_ms},
            {"symbol": "SOLUSDT", "status": "TRADING", "contractType": "PERPETUAL", "quoteAsset": "USDT", "onboardDate": old_ms},
            {"symbol": "NEWUSDT", "status": "TRADING", "contractType": "PERPETUAL", "quoteAsset": "USDT", "onboardDate": new_ms},
            {"symbol": "RISKUSDT", "status": "POSITION_RISK_CONTROL", "contractType": "PERPETUAL", "quoteAsset": "USDT", "onboardDate": old_ms},
            {"symbol": "WIDEUSDT", "status": "TRADING", "contractType": "PERPETUAL", "quoteAsset": "USDT", "onboardDate": old_ms},
            {"symbol": "THINUSDT", "status": "TRADING", "contractType": "PERPETUAL", "quoteAsset": "USDT", "onboardDate": old_ms},
        ],
        tickers_24h=[
            {"symbol": "BTCUSDT", "quoteVolume": "2500000000", "lastPrice": "65000", "priceChangePercent": "2.1"},
            {"symbol": "SOLUSDT", "quoteVolume": "450000000", "lastPrice": "160", "priceChangePercent": "5.4"},
            {"symbol": "NEWUSDT", "quoteVolume": "200000000", "lastPrice": "1.2", "priceChangePercent": "12.0"},
            {"symbol": "RISKUSDT", "quoteVolume": "100000000", "lastPrice": "2.5", "priceChangePercent": "1.0"},
            {"symbol": "WIDEUSDT", "quoteVolume": "50000000", "lastPrice": "10.0", "priceChangePercent": "1.0"},
            {"symbol": "THINUSDT", "quoteVolume": "100000", "lastPrice": "0.5", "priceChangePercent": "0.2"},
        ],
        book_tickers=[
            {"symbol": "BTCUSDT", "bidPrice": "65000", "askPrice": "65002"},
            {"symbol": "SOLUSDT", "bidPrice": "160.0", "askPrice": "160.05"},
            {"symbol": "NEWUSDT", "bidPrice": "1.20", "askPrice": "1.2005"},
            {"symbol": "RISKUSDT", "bidPrice": "2.50", "askPrice": "2.501"},
            {"symbol": "WIDEUSDT", "bidPrice": "10.0", "askPrice": "10.05"},  # 50 bps -> excluded!
            {"symbol": "THINUSDT", "bidPrice": "0.50", "askPrice": "0.5002"},
        ],
        now_utc=now,
    )
    assert len(all_c) == 6
    assert [c.symbol for c in shortlist] == ["BTCUSDT", "SOLUSDT"]
    reasons = {c.symbol: c.exclusion_reason for c in all_c}
    assert reasons["RISKUSDT"] == "POSITION_RISK_CONTROL"
    assert "listing_age" in (reasons["NEWUSDT"] or "")
    assert "wide_spread" in (reasons["WIDEUSDT"] or "")
    assert "thin_24h_vol" in (reasons["THINUSDT"] or "")

    # 2. Universal Cross-Coin LightGBM Model training + All-Coin Scan
    with Session(migrated_db) as session:
        _seed_coin(session, "BTCUSDT", now, n=320, seed=11)
        _seed_coin(session, "SOLUSDT", now, n=320, seed=22)

        mv = train_universal_cross_coin_model(session, artifacts_dir=tmp_path)
        assert mv.symbol == ALL_MARKET_AI_SYMBOL
        assert mv.market_type == MARKET_TYPE_FUTURES
        assert mv.metrics_json["coins_trained"] == 2
        assert "honest_assessment" in mv.baseline_comparison_json
        assert "buy_and_hold" in mv.baseline_comparison_json

        calm_news = lambda: NewsFeedSnapshot(
            fetched_at_utc=now - timedelta(minutes=5),
            feeds_succeeded=["coindesk", "decrypt", "federal_reserve"],
            items=[UntrustedNewsItem("coindesk", "Calm session", "", now, "INFO")],
        )
        scan_res = run_all_market_ai_scan(
            session=session,
            collect_candles=False,
            now_utc=now,
            news_fetcher=calm_news,
            screened_override=(all_c, shortlist),
        )
        assert scan_res["shortlisted_count"] == 2
        assert scan_res["signals_count"] == 2
        assert scan_res["executed_trade_ids"] == []  # bot starts STOPPED in signal_only!

        sigs = session.scalars(select(ScannerSignal)).all()
        assert len(sigs) == 2
        assert all(1 <= (s.selected_leverage or 0) <= FUTURES_MAX_LEVERAGE for s in sigs)
        assert all(s.leverage_reason for s in sigs)

        # 3. Daily report transparency includes dynamic leverage fields
        session.add(
            Trade(
                symbol="SOLUSDT",
                broker="binance_demo_usdtm_futures",
                market_type=MARKET_TYPE_FUTURES,
                leverage=3,
                selected_leverage=3,
                coin_exchange_max_leverage=20,
                leverage_reason="Auto 3x (ATR 2.9%)",
                margin_mode="isolated",
                side="long",
                qty=5.0,
                entry_price=160.0,
                stop_loss=152.0,
                status="open",
            )
        )
        session.commit()
        rep = build_daily_report_data(session, now_utc=now + timedelta(minutes=1))
        txt = format_daily_report_text(rep)
        assert "3x/20x max" in txt
        assert "Auto 3x (ATR 2.9%)" in txt


@pytest.mark.live_binance
def test_live_account_summary_candles_positions_and_manual_close_endpoints(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Verify raw Binance Futures info + normalized USDT parsing (5,000+ Demo USDT)
    parsed = parse_binance_demo_futures_balance(
        {
            "USDT": {"free": 0.0, "total": 0.0, "used": 0.0},
            "info": {
                "availableBalance": "5123.45",
                "totalWalletBalance": "5500.00",
                "totalMarginBalance": "5620.50",
                "totalUnrealizedProfit": "120.50",
                "totalInitialMargin": "497.05",
            },
        }
    )
    assert parsed["available_usdt"] == pytest.approx(5123.45)
    assert parsed["wallet_balance_usdt"] == pytest.approx(5500.0)
    assert parsed["margin_balance_usdt"] == pytest.approx(5620.5)
    assert parsed["margin_used_usdt"] == pytest.approx(497.05)
    assert parsed["total_unrealized_pnl_usdt"] == pytest.approx(120.5)

    # 2. Live FastAPI endpoint suite with JWT auth & zero DB leakage of unclosed candles
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "aegis-terminal-pass-99")
    monkeypatch.setenv("JWT_SECRET_KEY", "aegis-jwt-secret-key-0123456789abcdef0123")
    monkeypatch.setenv("BINANCE_DEMO_API_KEY", "")
    monkeypatch.setenv("BINANCE_DEMO_API_SECRET", "")
    monkeypatch.setenv("RESEND_API_KEY", "")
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
            # Unauthenticated blocked
            assert client.get("/api/account/summary").status_code == 401
            assert client.get("/api/positions/live").status_code == 401
            assert client.get("/api/market/candles/live").status_code == 401
            assert client.post("/api/positions/BTCUSDT/usdtm_futures/close").status_code == 401

            tok = client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "aegis-terminal-pass-99"},
            ).json()["access_token"]
            headers = {"Authorization": f"Bearer {tok}"}

            # Account summary returns clean degraded response when keys missing (never crashes)
            r_acc = client.get("/api/account/summary", headers=headers)
            assert r_acc.status_code == 200
            acc = r_acc.json()
            assert acc["degraded"] is True
            assert acc["max_open_trades"] == 10

            # Live forming candles from Binance Demo public API WITHOUT writing to PostgreSQL!
            with Session(migrated_db) as s:
                before_cnt = s.scalar(select(func.count()).select_from(Candle))
            r_c = client.get(
                "/api/market/candles/live?symbol=BTCUSDT&market_type=usdtm_futures&timeframe=1h&limit=30",
                headers=headers,
            )
            assert r_c.status_code == 200
            c_body = r_c.json()
            assert len(c_body["candles"]) >= 20
            assert c_body["last_price"] > 0
            with Session(migrated_db) as s:
                after_cnt = s.scalar(select(func.count()).select_from(Candle))
            assert after_cnt == before_cnt  # Unclosed forming candles NEVER persisted to DB!

            # Leverage mode 'auto' & manual cap up to 20x allowed, 21x blocked
            r_auto = client.post(
                "/api/bots/ALL_MARKET_AI/usdtm_futures/leverage",
                json={"leverage": 4, "leverage_mode": "auto"},
                headers=headers,
            )
            assert r_auto.status_code == 200
            assert r_auto.json()["leverage_mode"] == "auto"
            assert r_auto.json()["leverage"] == 4
            assert (
                client.post(
                    "/api/bots/ALL_MARKET_AI/usdtm_futures/leverage",
                    json={"leverage": 21, "leverage_mode": "manual"},
                    headers=headers,
                ).status_code
                == 400
            )

            # Live positions + manual emergency close + audit log + alert
            with Session(migrated_db) as s:
                s.add(
                    Trade(
                        symbol="BTCUSDT",
                        broker="binance_demo_usdtm_futures",
                        market_type=MARKET_TYPE_FUTURES,
                        leverage=3,
                        selected_leverage=3,
                        coin_exchange_max_leverage=20,
                        leverage_reason="Auto 3x",
                        margin_mode="isolated",
                        side="long",
                        qty=0.05,
                        entry_price=60_000.0,
                        stop_loss=58_500.0,
                        take_profit=63_000.0,
                        status="open",
                    )
                )
                s.commit()

            r_pos = client.get("/api/positions/live", headers=headers)
            assert r_pos.status_code == 200
            pos_list = r_pos.json()["positions"]
            assert len(pos_list) == 1
            assert pos_list[0]["symbol"] == "BTCUSDT"
            assert pos_list[0]["mark_price"] > 0
            assert pos_list[0]["selected_leverage"] == 3

            r_close = client.post(
                "/api/positions/BTCUSDT/usdtm_futures/close",
                json={"reason": "test_emergency_close"},
                headers=headers,
            )
            assert r_close.status_code == 200
            assert r_close.json()["status"] == "closed"

            with Session(migrated_db) as s:
                assert len(s.scalars(select(Trade).where(Trade.status == "open")).all()) == 0
                assert any(
                    a.category == "manual_position_close" for a in s.scalars(select(Alert)).all()
                )
                assert any(
                    l.module == "positions" for l in s.scalars(select(SystemLog)).all()
                )

            # Live /api/market/symbols & /api/scanner/run-now endpoints (JWT-authenticated)
            assert client.get("/api/market/symbols").status_code == 401
            assert client.post("/api/scanner/run-now", json={}).status_code == 401

            r_syms = client.get("/api/market/symbols?refresh=true", headers=headers)
            assert r_syms.status_code == 200
            syms_body = r_syms.json()
            assert syms_body["count"] > 0
            assert syms_body["shortlisted_count"] > 0
            assert all("coin_exchange_max_leverage" in s for s in syms_body["symbols"][:10])

            r_scan = client.post(
                "/api/scanner/run-now",
                json={"collect_candles": False, "shortlist_n": 10, "candle_limit": 30},
                headers=headers,
            )
            assert r_scan.status_code == 200
            scan_body = r_scan.json()
            assert scan_body["total_perpetuals_screened"] > 0
            assert scan_body["shortlisted_count"] > 0
            assert scan_body["executed_trade_ids"] == []  # bot still STOPPED in signal_only!
    finally:
        get_settings.cache_clear()


def test_all_market_ai_auto_demo_end_to_end_dynamic_leverage_and_reduce_1x(
    migrated_db, tmp_path: Path
) -> None:
    """Verify ALL_MARKET_AI -> dynamic 1x-5x leverage -> RiskEngine (1% risk) ->
    BinanceDemoExecutor (isolated + set_leverage + entry + SL + TP + idempotency + REDUCE=1x)."""
    from app.execution.binance_demo import BinanceDemoExecutor
    from app.ml.walk_forward import save_model_artifact
    from app.risk.engine import get_or_create_bot_state
    from app.safety import EXECUTION_MODE_AUTO_DEMO
    from app.scanner.all_coin import UNIVERSAL_FEATURE_COLS, build_cross_coin_features
    import lightgbm as lgb
    import pandas as pd

    now = datetime(2026, 6, 15, 10, 0, tzinfo=timezone.utc)
    old_dt = now - timedelta(days=200)

    class _RecordingDemoExchange:
        def __init__(self) -> None:
            self.urls = {"api": {"fapiPrivate": "https://demo-fapi.binance.com/fapi/v1"}}
            self.margin_calls: list[tuple[str, str]] = []
            self.leverage_calls: list[tuple[int, str]] = []
            self.orders: list[dict] = []

        def set_position_mode(self, _hedged, _sym): pass

        def set_margin_mode(self, mode, sym):
            self.margin_calls.append((mode, sym))

        def set_leverage(self, lev, sym):
            self.leverage_calls.append((int(lev), sym))

        def create_order(self, symbol, type, side, amount, price=None, params=None):
            self.orders.append({"symbol": symbol, "type": type, "side": side, "amount": amount, "params": params})
            if type == "STOP_MARKET":
                return {"id": f"sl-{len(self.orders)}"}
            if type == "TAKE_PROFIT_MARKET":
                return {"id": f"tp-{len(self.orders)}"}
            return {"id": f"mkt-{len(self.orders)}", "filled": amount}

    with Session(migrated_db) as session:
        # Seed calm steady uptrend (~1% hourly ATR -> dynamic leverage selects 4x or 5x!)
        t0 = now - timedelta(hours=320)
        for sym, base_px in (("BTCUSDT", 65_000.0), ("SOLUSDT", 150.0)):
            rets = np.where(np.arange(320) % 4 == 0, -0.001, 0.0015)
            close = base_px * np.exp(np.cumsum(rets))
            open_ = np.roll(close, 1)
            open_[0] = base_px
            recs = [
                CandleRecord(
                    symbol=sym,
                    market_type=MARKET_TYPE_FUTURES,
                    timeframe="1h",
                    open_time=t0 + timedelta(hours=i),
                    close_time=t0 + timedelta(hours=i + 1),
                    open=float(open_[i]),
                    high=float(max(open_[i], close[i]) * 1.003),
                    low=float(min(open_[i], close[i]) * 0.997),
                    close=float(close[i]),
                    volume=500.0,
                    source="test_e2e",
                )
                for i in range(320)
            ]
            ingest_candles(session, recs, sym, MARKET_TYPE_FUTURES, "1h", "test_e2e", now_utc=now + timedelta(minutes=5))

        # Train a universal model that emits high bullish probability on the uptrend features
        from app.collector.service import load_candles_df

        df_btc = load_candles_df(session, "BTCUSDT", MARKET_TYPE_FUTURES, "1h")
        feat = build_cross_coin_features(df_btc).dropna(subset=list(UNIVERSAL_FEATURE_COLS))
        y = np.ones(len(feat), dtype=int)
        y[0] = 0
        booster = lgb.train(
            {"objective": "binary", "verbose": -1, "min_data_in_leaf": 1, "num_leaves": 4},
            lgb.Dataset(feat[list(UNIVERSAL_FEATURE_COLS)], label=y),
            num_boost_round=15,
        )
        art = save_model_artifact(booster, tmp_path, ALL_MARKET_AI_SYMBOL, MARKET_TYPE_FUTURES, "e2e_v1", {})

        from app.db.models import ModelVersion

        mv = ModelVersion(
            symbol=ALL_MARKET_AI_SYMBOL,
            market_type=MARKET_TYPE_FUTURES,
            timeframe="1h",
            version_tag="e2e_v1",
            artifact_path=str(art),
            train_start=t0 - timedelta(days=200),
            train_end=t0 - timedelta(days=100),
            val_start=now - timedelta(days=95),
            val_end=now,
            metrics_json={
                "data_source": "binance_real_public_history",
                "total_return_pct": 0.18,
                "profit_factor": 1.45,
                "sharpe": 1.4,
                "deflated_sharpe": 1.0,
                "max_drawdown_pct": 0.06,
                "expectancy_pct": 0.0022,
                "stress_1_5x_return_pct": 0.08,
                "stress_1_5x_profit_factor": 1.20,
                "oos_trades": 120,
                "coins_trained": 8,
                "beats_buy_and_hold": True,
                "beats_ma_crossover": True,
                "execution_lag_verified": True,
                "non_overlapping_verified": True,
            },
            baseline_comparison_json={"honest_assessment": "test_approved"},
            status="active",
            approved_for_auto=True,
        )
        session.add(mv)
        session.flush()

        bot = get_or_create_bot_state(
            session, ALL_MARKET_AI_SYMBOL, MARKET_TYPE_FUTURES, leverage=2, leverage_mode="auto"
        )
        bot.active_model_id = mv.id
        bot.running = True
        bot.execution_mode = EXECUTION_MODE_AUTO_DEMO
        session.commit()

        screened = [
            ScreenedCoin("BTCUSDT", "TRADING", 2e9, 2.0, 65000.0, 65000.0, 1.0, 0.0001, old_dt, True, None, 10.0),
            ScreenedCoin("SOLUSDT", "TRADING", 5e8, 3.0, 150.0, 150.0, 2.0, 0.0001, old_dt, True, None, 9.0),
        ]
        calm_news = lambda: NewsFeedSnapshot(
            fetched_at_utc=now - timedelta(minutes=5),
            feeds_succeeded=["coindesk", "decrypt", "federal_reserve"],
            items=[UntrustedNewsItem("coindesk", "Calm session", "", now, "INFO")],
        )
        fake_ex = _RecordingDemoExchange()
        ex_factory = lambda mtype: BinanceDemoExecutor(mtype, exchange=fake_ex)

        # 1. Run ALL_MARKET_AI auto_demo scan -> executes with dynamic leverage (1x..5x), SL + TP!
        res = run_all_market_ai_scan(
            session=session,
            collect_candles=False,
            min_edge_pct=0.0005,
            now_utc=now,
            news_fetcher=calm_news,
            executor_factory=ex_factory,
            screened_override=(screened, screened),
        )
        assert len(res["executed_trade_ids"]) >= 1
        assert len(fake_ex.margin_calls) >= 1
        assert all(m == "isolated" for m, _ in fake_ex.margin_calls)
        assert len(fake_ex.leverage_calls) >= 1
        selected_lev = fake_ex.leverage_calls[0][0]
        assert 2 <= selected_lev <= FUTURES_MAX_LEVERAGE  # calm coin auto-selects >1x up to 5x!

        order_types = [o["type"] for o in fake_ex.orders]
        assert "market" in order_types
        assert "STOP_MARKET" in order_types
        assert "TAKE_PROFIT_MARKET" in order_types

        open_trades = list(session.scalars(select(Trade).where(Trade.status == "open")).all())
        assert len(open_trades) == len(res["executed_trade_ids"])
        for t in open_trades:
            assert t.selected_leverage == t.leverage
            assert 1 <= t.leverage <= FUTURES_MAX_LEVERAGE
            assert t.coin_exchange_max_leverage is not None
            assert t.leverage_reason and "Auto" in t.leverage_reason
            assert t.stop_order_id is not None

        # 2. Re-running same bar is strictly idempotent & never re-calls set_leverage on open coin (-4161 guard)!
        orders_before = len(fake_ex.orders)
        lev_calls_before = len(fake_ex.leverage_calls)
        run_all_market_ai_scan(
            session=session,
            collect_candles=False,
            min_edge_pct=0.0005,
            now_utc=now,
            news_fetcher=calm_news,
            executor_factory=ex_factory,
            screened_override=(screened, screened),
        )
        assert len(fake_ex.orders) == orders_before
        assert len(fake_ex.leverage_calls) == lev_calls_before

        # 3. Under REDUCE safety decision (partial RSS outage), dynamic leverage MUST force 1x!
        reduce_news = lambda: NewsFeedSnapshot(
            fetched_at_utc=now - timedelta(minutes=5),
            feeds_succeeded=["coindesk", "decrypt"],
            feeds_failed={"federal_reserve": "timeout"},
            items=[UntrustedNewsItem("coindesk", "Calm session", "", now, "INFO")],
        )
        res_red = run_all_market_ai_scan(
            session=session,
            collect_candles=False,
            min_edge_pct=0.0005,
            now_utc=now,
            news_fetcher=reduce_news,
            executor_factory=ex_factory,
            screened_override=(screened, screened),
        )
        assert res_red["safety_decision"]["decision"] == "REDUCE"
        assert all(s["selected_leverage"] == 1 for s in res_red["top_signals"])

