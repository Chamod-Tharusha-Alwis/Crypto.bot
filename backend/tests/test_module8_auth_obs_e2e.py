"""Tests for Module 8: JWT login auth, secret-redacting structured logs, alerts, and full E2E demo pipeline."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.collector.binance_public import fetch_binance_funding_rates, fetch_binance_klines
from app.collector.service import ingest_candles, ingest_funding_rates, load_candles_df
from app.config import get_settings
from app.db.models import Alert, SystemLog
from app.db.session import get_db
from app.execution.binance_demo import BinanceDemoExecutor
from app.execution.mt5_ea_executor import enqueue_mt5_demo_order
from app.indicators.engine import compute_indicators
from app.main import create_app
from app.observability.alerts import dispatch_alert
from app.observability.logging import record_system_log
from app.retraining.service import retrain_and_maybe_promote
from app.risk.engine import AccountState, MarketSnapshot, OrderIntent, RiskEngine
from app.safety import MARKET_TYPE_FUTURES, MARKET_TYPE_MT5_DEMO, MARKET_TYPE_SPOT


def test_jwt_auth_protects_control_and_dashboard_endpoints(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADMIN_USERNAME", "operator")
    monkeypatch.setenv("ADMIN_PASSWORD", "super-secret-pass-987")
    monkeypatch.setenv("JWT_SECRET_KEY", "jwt-test-secret-0123456789abcdef0123456789")
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("DISABLE_STARTUP_DB_SEED", "1")
    get_settings.cache_clear()

    app = create_app()

    def _override_db():
        with Session(migrated_db) as s:
            yield s

    app.dependency_overrides[get_db] = _override_db

    try:
        with TestClient(app) as client:
            # Public health works without auth
            assert client.get("/health").status_code == 200

            # Protected endpoints reject unauthenticated calls with 401
            assert client.get("/api/dashboard/overview").status_code == 401
            assert client.post("/api/bots/BTCUSDT/usdtm_futures/start").status_code == 401
            assert client.get("/api/auth/me").status_code == 401

            # Bad password returns 401
            assert (
                client.post(
                    "/api/auth/login", json={"username": "operator", "password": "wrong"}
                ).status_code
                == 401
            )

            # Valid login issues Bearer JWT
            r = client.post(
                "/api/auth/login",
                json={"username": "operator", "password": "super-secret-pass-987"},
            )
            assert r.status_code == 200
            token = r.json()["access_token"]
            headers = {"Authorization": f"Bearer {token}"}

            me = client.get("/api/auth/me", headers=headers)
            assert me.status_code == 200
            assert me.json()["username"] == "operator"
            assert client.get("/api/dashboard/overview", headers=headers).status_code == 200
    finally:
        get_settings.cache_clear()


def test_secret_redaction_and_alert_webhook_dispatch(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_api_secret = "VERY_SENSITIVE_DEMO_SECRET_VALUE_999"
    fake_bridge_tok = "MT5_SUPER_TOKEN_888"
    monkeypatch.setenv("BINANCE_DEMO_API_SECRET", fake_api_secret)
    monkeypatch.setenv("MT5_EA_BRIDGE_TOKEN", fake_bridge_tok)
    monkeypatch.setenv("RESEND_API_KEY", "")
    monkeypatch.setenv("ALERT_EMAIL_TO", "")
    get_settings.cache_clear()

    sent_payloads: list[dict[str, Any]] = []

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        sent_payloads.append(dict(request.headers))
        return httpx.Response(200, json={"ok": True})

    try:
        with Session(migrated_db) as session:
            log_row = record_system_log(
                session,
                level="ERROR",
                module="execution",
                message=f"Auth failed using {fake_api_secret} and {fake_bridge_tok}",
                context={"api_secret": fake_api_secret, "nested": {"token": fake_bridge_tok}, "symbol": "BTCUSDT"},
            )
            assert log_row is not None
            assert fake_api_secret not in log_row.message
            assert fake_bridge_tok not in log_row.message
            assert log_row.context_json["api_secret"] == "[REDACTED]"
            assert log_row.context_json["nested"]["token"] == "[REDACTED]"
            assert log_row.context_json["symbol"] == "BTCUSDT"

            with httpx.Client(transport=httpx.MockTransport(_mock_handler)) as mock_http:
                alert = dispatch_alert(
                    session,
                    severity="CRITICAL",
                    category="risk_error",
                    message=f"Stop error leak check {fake_api_secret}",
                    webhook_url="https://hooks.example.local/alert",
                    http_client=mock_http,
                )
            assert alert.delivered is True
            assert fake_api_secret not in alert.message
            assert len(sent_payloads) == 1

            # Verify DB contains zero plaintext secrets
            all_logs = session.scalars(select(SystemLog)).all()
            all_alerts = session.scalars(select(Alert)).all()
            assert all(fake_api_secret not in r.message for r in all_logs)
            assert all(fake_api_secret not in a.message for a in all_alerts)
    finally:
        get_settings.cache_clear()


class _DemoMockExchange:
    def __init__(self, fill_price: float = 48500.0) -> None:
        self.urls = {"api": {"fapiPrivate": "https://demo-fapi.binance.com/fapi/v1"}}
        self.fill_price = fill_price

    def set_position_mode(self, _hedged: bool, _symbol: str) -> None:
        pass

    def set_margin_mode(self, _mode: str, _symbol: str) -> None:
        pass

    def set_leverage(self, _leverage: int, _symbol: str) -> None:
        pass

    def create_order(self, symbol: str, type: str, side: str, amount: float, price=None, params=None):
        if type == "STOP_MARKET":
            return {"id": "demo-sl-1001"}
        return {"id": "demo-mkt-1001", "average": self.fill_price, "filled": amount}


@pytest.mark.live_binance
def test_end_to_end_demo_pipeline_on_postgres(
    migrated_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full E2E demo pipeline across Modules 1-8 on real PostgreSQL:
    1. Live Binance Demo fetch (BTCUSDT futures klines + funding rates) + MT5 EA XAUUSD upload
    2. Causal indicators (Module 2) + walk-forward LightGBM & retraining check (Modules 4 & 6)
    3. RiskEngine 1% sizing + pre-liq SL + demo execution (Module 5)
    4. Authenticated Dashboard API overview showing separated markets, trades, models, alerts (Modules 7 & 8)
    """
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "e2e-admin-password-456")
    monkeypatch.setenv("JWT_SECRET_KEY", "e2e-jwt-secret-key-0123456789abcdef0123")
    monkeypatch.setenv("MT5_EA_BRIDGE_TOKEN", "e2e-mt5-ea-token")
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("DISABLE_STARTUP_DB_SEED", "1")
    get_settings.cache_clear()

    app = create_app()

    def _override_db():
        with Session(migrated_db) as s:
            yield s

    app.dependency_overrides[get_db] = _override_db

    try:
        # 1. Fetch real closed BTCUSDT futures candles & funding from demo-fapi.binance.com
        fut_candles = fetch_binance_klines("BTCUSDT", MARKET_TYPE_FUTURES, "1h", limit=360)
        funding_recs = fetch_binance_funding_rates("BTCUSDT", limit=100)

        with Session(migrated_db) as session:
            rep = ingest_candles(
                session, fut_candles, "BTCUSDT", MARKET_TYPE_FUTURES, "1h", "binance_demo_futures"
            )
            assert rep.rows_inserted >= 300
            assert rep.gaps_found == 0
            ingest_funding_rates(session, funding_recs, "BTCUSDT")

            # 2. Causal indicators + honest retraining evaluation (likely rejected on poor real OOS — never faked!)
            df_fut = load_candles_df(session, "BTCUSDT", MARKET_TYPE_FUTURES, "1h")
            feat = compute_indicators(df_fut)
            latest_bar = feat.iloc[-1]
            assert float(latest_bar["atr_14"]) > 0

            mv = retrain_and_maybe_promote(
                session,
                symbol="BTCUSDT",
                market_type=MARKET_TYPE_FUTURES,
                timeframe="1h",
                artifacts_root=tmp_path,
            )
            assert mv.status in {"active", "rejected"}
            assert "honest_assessment" in mv.baseline_comparison_json

            # 3. RiskEngine approves 1% trade with pre-liq SL -> BinanceDemoExecutor opens demo trade
            dec = RiskEngine().evaluate(
                session=session,
                intent=OrderIntent("BTCUSDT", MARKET_TYPE_FUTURES, "long", 0.65, model_version_id=mv.id),
                account=AccountState(equity=10_000.0, balance=10_000.0, day_start_equity=10_000.0),
                market=MarketSnapshot(
                    price=float(latest_bar["close"]), atr_14=float(latest_bar["atr_14"])
                ),
            )
            assert dec.approved is True
            assert dec.risk_amount <= 100.0 + 1e-6

            trade = BinanceDemoExecutor(
                MARKET_TYPE_FUTURES, exchange=_DemoMockExchange(fill_price=dec.entry_price)
            ).execute(session, dec)
            assert trade.status == "open"
            assert trade.stop_order_id == "demo-sl-1001"

            # Enqueue an XAUUSD demo order for the local MQL5 EA
            dec_xau = RiskEngine().evaluate(
                session=session,
                intent=OrderIntent("XAUUSD", MARKET_TYPE_MT5_DEMO, "short", 0.7),
                account=AccountState(equity=10_000.0, balance=10_000.0, day_start_equity=10_000.0),
                market=MarketSnapshot(price=2650.0, atr_14=8.0),
            )
            assert dec_xau.approved is True
            enqueue_mt5_demo_order(session, dec_xau)

        # 4. Verify via live FastAPI TestClient: MT5 EA demo bridge + JWT Dashboard overview
        with TestClient(app) as client:
            now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
            ea_resp = client.post(
                "/api/mt5-ea/candles",
                json={
                    "account_trade_mode": 0,
                    "symbol": "XAUUSD",
                    "timeframe": "1h",
                    "candles": [
                        {
                            "open_time_utc": (now - timedelta(hours=2)).isoformat(),
                            "open": 2648.0,
                            "high": 2652.0,
                            "low": 2645.0,
                            "close": 2650.0,
                            "volume": 100.0,
                        }
                    ],
                },
                headers={"X-MT5-Bridge-Token": "e2e-mt5-ea-token"},
            )
            assert ea_resp.status_code == 200
            assert ea_resp.json()["rows_inserted"] == 1

            login_resp = client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "e2e-admin-password-456"},
            )
            assert login_resp.status_code == 200
            headers = {"Authorization": f"Bearer {login_resp.json()['access_token']}"}

            ov_all = client.get("/api/dashboard/overview", headers=headers).json()
            assert ov_all["mode"] == "paper_demo"
            assert ov_all["real_money_enabled"] is False
            assert len(ov_all["trades"]) == 2
            assert len(ov_all["models"]) == 1
            assert len(ov_all["data_quality"]) == 2

            # Spot filter strictly isolated (0 trades, 0 models)
            ov_spot = client.get(
                f"/api/dashboard/overview?market_type={MARKET_TYPE_SPOT}", headers=headers
            ).json()
            assert len(ov_spot["trades"]) == 0
            assert len(ov_spot["models"]) == 0
    finally:
        get_settings.cache_clear()
