"""Module 17 Tests: Live Demo Ticker & Aligned Candles Source + AI Model & Bot Performance Analytics.

PAPER / DEMO ONLY. Tests strictly on PostgreSQL + Binance Demo / mocks — zero real orders.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy.orm import Session

from app.api.live_market import fetch_live_candles_with_forming, fetch_live_ticker
from app.collector.schemas import CandleRecord
from app.collector.service import ingest_candles
from app.config import get_settings
from app.db.models import (
    Alert,
    BotState,
    EquitySnapshot,
    MarketSafetyDecision,
    ModelVersion,
    Trade,
)
from app.db.session import get_db
from app.main import create_app
from app.safety import ACCOUNT_ENV_DEMO, ACCOUNT_ENV_REAL, MARKET_TYPE_FUTURES, MARKET_TYPE_SPOT


def _setup_test_client(migrated_db, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "aegis-perf-pass-99")
    monkeypatch.setenv("JWT_SECRET_KEY", "aegis-perf-jwt-secret-0123456789abcdef0123")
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
    return TestClient(app)


def _auth_headers(client: TestClient) -> dict[str, str]:
    tok = client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "aegis-perf-pass-99"},
    ).json()["access_token"]
    return {"Authorization": f"Bearer {tok}"}


def test_live_ticker_and_aligned_candles_source_and_fallback(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify /api/market/ticker/live, db_fallback staleness, and candles scale alignment."""
    now = datetime.now(timezone.utc)

    # 1. Seed a deliberately mismatched-scale BTCUSDT candle ($5.0) in PostgreSQL
    with Session(migrated_db) as s:
        t0 = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=70)
        recs = [
            CandleRecord(
                symbol="BTCUSDT",
                market_type=MARKET_TYPE_FUTURES,
                timeframe="1h",
                open_time=t0 + timedelta(hours=i),
                close_time=t0 + timedelta(hours=i + 1),
                open=5.0,
                high=5.2,
                low=4.8,
                close=5.1,
                volume=10.0,
                source="stale_mismatch_test",
            )
            for i in range(65)
        ]
        ingest_candles(s, recs, "BTCUSDT", MARKET_TYPE_FUTURES, "1h", "stale_mismatch_test", now_utc=now)

        # Mock failing HTTP client -> clean db_fallback with stale=True
        class _FailClient:
            def get(self, *args, **kwargs):
                raise httpx.ConnectError("simulated outage")

            def close(self):
                pass

        fb_ticker = fetch_live_ticker(s, "BTCUSDT", MARKET_TYPE_FUTURES, client=_FailClient())
        assert fb_ticker["source"] == "db_fallback"
        assert fb_ticker["stale"] is True
        assert fb_ticker["mark_price"] == pytest.approx(5.1)

        fb_candles = fetch_live_candles_with_forming(
            s, "BTCUSDT", MARKET_TYPE_FUTURES, "1h", limit=40, client=_FailClient()
        )
        assert fb_candles["source"] == "db_fallback"
        assert fb_candles["stale"] is True

        # Mock live Binance Demo responses at realistic ~$90,000 scale -> never mixes $5 DB bars!
        base_ms = int((now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=3)).timestamp() * 1000)

        class _MockDemoHttp:
            def get(self, url, params=None):
                class _Resp:
                    status_code = 200

                    def __init__(self, payload):
                        self._p = payload

                    def raise_for_status(self):
                        pass

                    def json(self):
                        return self._p

                if "premiumIndex" in url:
                    return _Resp({"symbol": "BTCUSDT", "markPrice": "90123.50", "indexPrice": "90110.00", "time": int(now.timestamp() * 1000)})
                if "ticker/24hr" in url:
                    return _Resp({"symbol": "BTCUSDT", "lastPrice": "90125.00", "priceChangePercent": "2.45", "bidPrice": "90124.0", "askPrice": "90126.0"})
                if "bookTicker" in url:
                    return _Resp({"symbol": "BTCUSDT", "bidPrice": "90124.0", "askPrice": "90126.0"})
                if "klines" in url:
                    rows = []
                    for i in range(4):
                        oms = base_ms + i * 3600_000
                        cms = oms + 3599_999
                        rows.append([oms, "90000", "90200", "89900", "90123.50", "123.4", cms])
                    return _Resp(rows)
                raise AssertionError(f"Unexpected URL {url}")

            def close(self):
                pass

        live_t = fetch_live_ticker(s, "BTCUSDT", MARKET_TYPE_FUTURES, client=_MockDemoHttp())
        assert live_t["source"] == "demo_fapi"
        assert live_t["stale"] is False
        assert live_t["mark_price"] == pytest.approx(90123.5)
        assert live_t["last_price"] == pytest.approx(90125.0)
        assert live_t["index_price"] == pytest.approx(90110.0)
        assert live_t["bid"] == pytest.approx(90124.0)
        assert live_t["ask"] == pytest.approx(90126.0)
        assert live_t["price_change_pct_24h"] == pytest.approx(2.45)

        spot_t = fetch_live_ticker(s, "BTCUSDT", MARKET_TYPE_SPOT, client=_MockDemoHttp())
        assert spot_t["source"] == "demo_spot"
        assert spot_t["stale"] is False
        assert spot_t["last_price"] == pytest.approx(90125.0)

        live_c = fetch_live_candles_with_forming(
            s, "BTCUSDT", MARKET_TYPE_FUTURES, "1h", limit=40, client=_MockDemoHttp()
        )
        assert live_c["source"] == "demo_fapi"
        assert live_c["stale"] is False
        assert all(bar["close"] > 50_000.0 for bar in live_c["candles"])  # $5 DB bars NEVER mixed!

    # 2. HTTP endpoint auth & live Binance Demo check
    try:
        with _setup_test_client(migrated_db, monkeypatch) as client:
            assert client.get("/api/market/ticker/live").status_code == 401
            headers = _auth_headers(client)
            r = client.get(
                "/api/market/ticker/live?symbol=BTCUSDT&market_type=usdtm_futures",
                headers=headers,
            )
            assert r.status_code == 200
            body = r.json()
            assert body["symbol"] == "BTCUSDT"
            assert body["source"] in ("demo_fapi", "db_fallback")
            assert "mark_price" in body and "last_price" in body and "server_time_ms" in body
    finally:
        get_settings.cache_clear()


def test_performance_models_presets_custom_boundaries_empty_and_env_isolation(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify GET /api/performance/models across all presets, custom bounds, invalid inputs, empty windows, and demo/real isolation."""
    now = datetime.now(timezone.utc)
    t_2d = now - timedelta(days=2)
    t_20d = now - timedelta(days=20)
    t_75d = now - timedelta(days=75)

    with Session(migrated_db) as s:
        m_recent = ModelVersion(
            symbol="ALL_MARKET_AI",
            market_type=MARKET_TYPE_FUTURES,
            timeframe="30m",
            version_tag="v_recent_2d",
            artifact_path="/tmp/m1.txt",
            train_start=t_2d - timedelta(days=200),
            train_end=t_2d - timedelta(days=100),
            val_start=t_2d - timedelta(days=95),
            val_end=t_2d,
            metrics_json={
                "data_source": "binance_real_public_history",
                "total_return_pct": 0.14,
                "sharpe": 1.65,
                "deflated_sharpe": 1.15,
                "profit_factor": 1.8,
                "max_drawdown_pct": 0.04,
                "expectancy_pct": 0.0020,
                "stress_1_5x_return_pct": 0.07,
                "stress_1_5x_profit_factor": 1.25,
                "total_trades": 120,
                "oos_trades": 120,
                "coins_trained": 8,
                "beats_buy_and_hold": True,
                "beats_ma_crossover": True,
                "execution_lag_verified": True,
                "non_overlapping_verified": True,
            },
            baseline_comparison_json={"buy_and_hold": {"total_return_pct": 0.06}, "ma_crossover": {"total_return_pct": 0.03}},
            status="active",
            approved_for_auto=True,
            decision_reason="Beat baselines OOS",
            promoted_at=t_2d,
            created_at=t_2d,
        )
        m_mid = ModelVersion(
            symbol="ALL_MARKET_AI",
            market_type=MARKET_TYPE_FUTURES,
            timeframe="30m",
            version_tag="v_mid_20d",
            artifact_path="/tmp/m2.txt",
            train_start=t_20d - timedelta(days=30),
            train_end=t_20d - timedelta(days=5),
            val_start=t_20d - timedelta(days=5),
            val_end=t_20d,
            metrics_json={"total_return_pct": -0.02, "sharpe": -0.3, "profit_factor": 0.85, "max_drawdown_pct": 0.08, "total_trades": 30},
            baseline_comparison_json={"buy_and_hold": {"total_return_pct": 0.05}, "ma_crossover": {"total_return_pct": 0.01}},
            status="rejected",
            approved_for_auto=False,
            decision_reason="Underperformed buy-and-hold",
            created_at=t_20d,
        )
        m_old = ModelVersion(
            symbol="BTCUSDT",
            market_type=MARKET_TYPE_FUTURES,
            timeframe="1h",
            version_tag="v_old_75d",
            artifact_path="/tmp/m3.txt",
            train_start=t_75d - timedelta(days=30),
            train_end=t_75d - timedelta(days=5),
            val_start=t_75d - timedelta(days=5),
            val_end=t_75d,
            metrics_json={"total_return_pct": 0.08, "sharpe": 1.1, "profit_factor": 1.3, "max_drawdown_pct": 0.06, "total_trades": 55},
            baseline_comparison_json={"buy_and_hold": {"total_return_pct": 0.04}, "ma_crossover": {"total_return_pct": 0.02}},
            status="rolled_back",
            approved_for_auto=False,
            decision_reason="Rolled back by operator",
            created_at=t_75d,
        )
        s.add_all([m_recent, m_mid, m_old])
        s.flush()

        # Demo trade linked to m_recent (+12.50 USDT) vs Real trade linked to m_recent (-3.00 USDT)
        s.add(
            Trade(
                account_env=ACCOUNT_ENV_DEMO,
                symbol="SOLUSDT",
                broker="binance_demo_usdtm_futures",
                market_type=MARKET_TYPE_FUTURES,
                leverage=2,
                selected_leverage=2,
                margin_mode="isolated",
                side="long",
                qty=1.0,
                entry_price=100.0,
                exit_price=112.5,
                stop_loss=96.0,
                fee=0.1,
                funding_paid=0.05,
                pnl=12.5,
                status="closed",
                model_version_id=m_recent.id,
                opened_at=t_2d + timedelta(hours=1),
                closed_at=t_2d + timedelta(hours=4),
            )
        )
        s.add(
            Trade(
                account_env=ACCOUNT_ENV_REAL,
                symbol="SOLUSDT",
                broker="binance_real_usdtm_futures",
                market_type=MARKET_TYPE_FUTURES,
                leverage=2,
                selected_leverage=2,
                margin_mode="isolated",
                side="long",
                qty=0.5,
                entry_price=100.0,
                exit_price=94.0,
                stop_loss=94.0,
                fee=0.05,
                funding_paid=0.01,
                pnl=-3.0,
                status="closed",
                model_version_id=m_recent.id,
                opened_at=t_2d + timedelta(hours=2),
                closed_at=t_2d + timedelta(hours=5),
            )
        )
        s.add(
            Alert(
                severity="WARNING",
                category="model_rollback",
                message="Rolled back BTCUSDT model to previous version",
                delivered=True,
                created_at=t_2d + timedelta(hours=3),
            )
        )
        s.commit()

    try:
        with _setup_test_client(migrated_db, monkeypatch) as client:
            assert client.get("/api/performance/models").status_code == 401
            headers = _auth_headers(client)

            # Verify all 8 presets return 200 and enforce exact date windows
            for preset in ("1d", "3d", "7d", "14d", "30d", "45d", "60d", "90d"):
                r = client.get(f"/api/performance/models?range={preset}&account_env=demo", headers=headers)
                assert r.status_code == 200, f"Preset {preset} failed: {r.text}"

            r_1d = client.get("/api/performance/models?range=1d&account_env=demo", headers=headers).json()
            assert r_1d["no_data"] is True
            assert r_1d["summary"]["total_models"] == 0

            r_3d = client.get("/api/performance/models?range=3d&account_env=demo", headers=headers).json()
            assert r_3d["no_data"] is False
            assert [m["version_tag"] for m in r_3d["models"]] == ["v_recent_2d"]
            assert r_3d["summary"]["live_net_pnl_usdt"] == pytest.approx(12.5)  # strictly DEMO, no real -3.0!
            assert r_3d["summary"]["rolled_back_count"] == 1
            assert len(r_3d["timeline"]) >= 2

            r_30d = client.get("/api/performance/models?range=30d&account_env=demo", headers=headers).json()
            assert {m["version_tag"] for m in r_30d["models"]} == {"v_recent_2d", "v_mid_20d"}

            r_90d = client.get("/api/performance/models?range=90d&account_env=demo", headers=headers).json()
            assert {m["version_tag"] for m in r_90d["models"]} == {"v_recent_2d", "v_mid_20d", "v_old_75d"}
            assert r_90d["summary"]["best_model_tag"] == "v_recent_2d"

            # Strict demo vs real isolation
            r_real = client.get("/api/performance/models?range=30d&account_env=real", headers=headers).json()
            assert r_real["account_env"] == "real"
            assert [m["version_tag"] for m in r_real["models"]] == ["v_recent_2d"]
            assert r_real["summary"]["live_net_pnl_usdt"] == pytest.approx(-3.0)

            # Custom date range inside [25d ago, 15d ago] captures ONLY v_mid_20d
            c_from = (now - timedelta(days=25)).strftime("%Y-%m-%d")
            c_to = (now - timedelta(days=15)).strftime("%Y-%m-%d")
            r_cust = client.get(
                f"/api/performance/models?range=custom&from={c_from}&to={c_to}&account_env=demo",
                headers=headers,
            )
            assert r_cust.status_code == 200
            assert [m["version_tag"] for m in r_cust.json()["models"]] == ["v_mid_20d"]

            # Empty historical custom window -> clean zeroed metrics with no_data=True (never 500)
            r_empty = client.get(
                "/api/performance/models?range=custom&from=2024-01-01&to=2024-01-10&account_env=demo",
                headers=headers,
            )
            assert r_empty.status_code == 200
            assert r_empty.json()["no_data"] is True
            assert r_empty.json()["summary"]["avg_oos_return_pct"] == 0.0

            # Invalid ranges rejected cleanly with 400
            assert client.get(
                "/api/performance/models?range=custom&from=2026-05-10&to=2026-05-01",
                headers=headers,
            ).status_code == 400
            assert client.get(
                "/api/performance/models?range=custom&from=2024-01-01&to=2026-01-01",
                headers=headers,
            ).status_code == 400
            assert client.get("/api/performance/models?range=999d", headers=headers).status_code == 400
            assert client.get("/api/performance/models?account_env=prod", headers=headers).status_code == 400
    finally:
        get_settings.cache_clear()


def test_performance_bots_modes_equity_drawdown_markers_and_demo_real_isolation(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify GET /api/performance/bots mode filtering, equity/drawdown series, markers, empty windows, and demo/real isolation."""
    now = datetime.now(timezone.utc)
    t1 = now - timedelta(days=5)
    t2 = now - timedelta(days=3)
    t3 = now - timedelta(days=1)

    with Session(migrated_db) as s:
        mv_app = ModelVersion(
            symbol="ALL_MARKET_AI",
            market_type=MARKET_TYPE_FUTURES,
            timeframe="30m",
            version_tag="bot_perf_approved_v1",
            artifact_path="/tmp/app.txt",
            train_start=now - timedelta(days=40),
            train_end=now - timedelta(days=10),
            val_start=now - timedelta(days=10),
            val_end=now - timedelta(days=6),
            metrics_json={"total_return_pct": 0.10, "sharpe": 1.3},
            baseline_comparison_json={},
            status="active",
            approved_for_auto=True,
            created_at=now - timedelta(days=6),
        )
        s.add(mv_app)
        s.flush()

        s.add(
            BotState(
                symbol="SOLUSDT",
                market_type=MARKET_TYPE_FUTURES,
                account_env=ACCOUNT_ENV_DEMO,
                leverage=3,
                leverage_mode="auto",
                margin_mode="isolated",
                position_mode="one_way",
                execution_mode="auto_demo",
                running=True,
                active_model_id=mv_app.id,
            )
        )
        s.add(
            BotState(
                symbol="ETHUSDT",
                market_type=MARKET_TYPE_FUTURES,
                account_env=ACCOUNT_ENV_DEMO,
                leverage=2,
                leverage_mode="auto",
                margin_mode="isolated",
                position_mode="one_way",
                execution_mode="experimental_demo_auto",
                running=True,
            )
        )

        # 1. Approved DEMO trade (+8.0 net, 4x)
        s.add(
            Trade(
                account_env=ACCOUNT_ENV_DEMO,
                symbol="SOLUSDT",
                broker="binance_demo_usdtm_futures",
                market_type=MARKET_TYPE_FUTURES,
                leverage=4,
                selected_leverage=4,
                margin_mode="isolated",
                side="long",
                qty=1.0,
                entry_price=100.0,
                exit_price=108.5,
                stop_loss=96.0,
                fee=0.3,
                slippage=0.1,
                funding_paid=0.1,
                pnl=8.0,
                status="closed",
                reason="auto_demo_tp",
                model_version_id=mv_app.id,
                opened_at=t1,
                closed_at=t1 + timedelta(hours=6),
            )
        )
        # 2. Experimental DEMO trade (-2.5 net, 2x)
        s.add(
            Trade(
                account_env=ACCOUNT_ENV_DEMO,
                symbol="ETHUSDT",
                broker="binance_demo_usdtm_futures",
                market_type=MARKET_TYPE_FUTURES,
                leverage=2,
                selected_leverage=2,
                margin_mode="isolated",
                side="short",
                qty=0.1,
                entry_price=3000.0,
                exit_price=3025.0,
                stop_loss=3025.0,
                fee=0.2,
                slippage=0.05,
                funding_paid=0.02,
                pnl=-2.5,
                status="closed",
                reason="experimental_demo_sl",
                model_version_id=None,
                opened_at=t2,
                closed_at=t2 + timedelta(hours=3),
            )
        )
        # 3. REAL trade (+50.0 net, 5x) — MUST NOT leak into DEMO!
        s.add(
            Trade(
                account_env=ACCOUNT_ENV_REAL,
                symbol="SOLUSDT",
                broker="binance_real_usdtm_futures",
                market_type=MARKET_TYPE_FUTURES,
                leverage=5,
                selected_leverage=5,
                margin_mode="isolated",
                side="long",
                qty=2.0,
                entry_price=100.0,
                exit_price=125.0,
                stop_loss=96.0,
                fee=0.4,
                funding_paid=0.05,
                pnl=50.0,
                status="closed",
                reason="real_approved_tp",
                model_version_id=mv_app.id,
                opened_at=t3,
                closed_at=t3 + timedelta(hours=2),
            )
        )

        # Equity snapshots (demo only)
        s.add_all(
            [
                EquitySnapshot(
                    account_env=ACCOUNT_ENV_DEMO,
                    symbol="ALL_MARKET_AI",
                    market_type=MARKET_TYPE_FUTURES,
                    timestamp=t1,
                    equity=100.0,
                    balance=100.0,
                    peak_equity=100.0,
                    drawdown_pct=0.0,
                ),
                EquitySnapshot(
                    account_env=ACCOUNT_ENV_DEMO,
                    symbol="ALL_MARKET_AI",
                    market_type=MARKET_TYPE_FUTURES,
                    timestamp=t1 + timedelta(hours=6),
                    equity=108.0,
                    balance=108.0,
                    peak_equity=108.0,
                    drawdown_pct=0.0,
                ),
                EquitySnapshot(
                    account_env=ACCOUNT_ENV_DEMO,
                    symbol="ALL_MARKET_AI",
                    market_type=MARKET_TYPE_FUTURES,
                    timestamp=t2 + timedelta(hours=3),
                    equity=105.5,
                    balance=105.5,
                    peak_equity=108.0,
                    drawdown_pct=2.5 / 108.0,
                ),
            ]
        )

        # Safety PAUSE + Kill Switch markers
        s.add(
            MarketSafetyDecision(
                symbol="BTCUSDT",
                decision="PAUSE",
                size_multiplier=0.0,
                reasons_json=["FOMC blackout window"],
                evaluated_at=t2,
            )
        )
        s.add(
            Alert(
                severity="CRITICAL",
                category="kill_switch",
                message="Daily loss limit reached on demo",
                delivered=True,
                created_at=t3,
            )
        )
        s.commit()

    try:
        with _setup_test_client(migrated_db, monkeypatch) as client:
            assert client.get("/api/performance/bots").status_code == 401
            headers = _auth_headers(client)

            # DEMO mode=all -> sees both demo trades (+5.5 net), NOT real +50.0!
            r_all = client.get("/api/performance/bots?range=7d&account_env=demo&mode=all", headers=headers)
            assert r_all.status_code == 200
            d_all = r_all.json()
            assert d_all["no_data"] is False
            assert d_all["summary"]["trade_count"] == 2
            assert d_all["summary"]["realized_pnl_net_usdt"] == pytest.approx(5.5)
            assert d_all["summary"]["win_rate"] == pytest.approx(0.5)
            assert d_all["summary"]["total_fees_usdt"] == pytest.approx(0.5)
            assert d_all["summary"]["total_funding_usdt"] == pytest.approx(0.12)
            assert d_all["leverage_stats"]["avg_leverage"] == pytest.approx(3.0)
            assert d_all["leverage_stats"]["min_leverage"] == 2
            assert d_all["leverage_stats"]["max_leverage"] == 4
            assert len(d_all["equity_series"]) == 3
            assert len(d_all["per_bot"]) == 2
            marker_types = {m["type"] for m in d_all["markers"]}
            assert "PAUSE" in marker_types and "KILL_SWITCH" in marker_types

            # DEMO mode=approved -> ONLY SOLUSDT (+8.0)
            r_app = client.get(
                "/api/performance/bots?range=7d&account_env=demo&mode=approved",
                headers=headers,
            ).json()
            assert r_app["summary"]["trade_count"] == 1
            assert r_app["summary"]["realized_pnl_net_usdt"] == pytest.approx(8.0)
            assert r_app["per_bot"][0]["symbol"] == "SOLUSDT"

            # DEMO mode=experimental -> ONLY ETHUSDT (-2.5)
            r_exp = client.get(
                "/api/performance/bots?range=7d&account_env=demo&mode=experimental",
                headers=headers,
            ).json()
            assert r_exp["summary"]["trade_count"] == 1
            assert r_exp["summary"]["realized_pnl_net_usdt"] == pytest.approx(-2.5)
            assert r_exp["per_bot"][0]["symbol"] == "ETHUSDT"

            # bot_id filter
            r_bot = client.get(
                "/api/performance/bots?range=7d&account_env=demo&bot_id=SOLUSDT:usdtm_futures",
                headers=headers,
            ).json()
            assert r_bot["summary"]["trade_count"] == 1
            assert r_bot["per_bot"][0]["symbol"] == "SOLUSDT"

            # REAL env isolation -> ONLY real +50.0 trade, NEVER demo trades!
            r_real = client.get(
                "/api/performance/bots?range=7d&account_env=real&mode=all",
                headers=headers,
            ).json()
            assert r_real["account_env"] == "real"
            assert r_real["summary"]["trade_count"] == 1
            assert r_real["summary"]["realized_pnl_net_usdt"] == pytest.approx(50.0)
            assert r_real["leverage_stats"]["max_leverage"] == 5

            # Empty window returns clean zeroed metrics + no_data=True
            r_empty = client.get(
                "/api/performance/bots?range=custom&from=2024-02-01&to=2024-02-10&account_env=demo",
                headers=headers,
            )
            assert r_empty.status_code == 200
            assert r_empty.json()["no_data"] is True
            assert r_empty.json()["summary"]["realized_pnl_net_usdt"] == 0.0

            # Invalid mode or custom bounds -> 400
            assert client.get("/api/performance/bots?mode=yolo", headers=headers).status_code == 400
            assert client.get(
                "/api/performance/bots?range=custom&from=2026-08-10&to=2026-08-01",
                headers=headers,
            ).status_code == 400
    finally:
        get_settings.cache_clear()
