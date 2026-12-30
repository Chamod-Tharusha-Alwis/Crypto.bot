"""Tests for Module 15: Authenticated 'Test Demo Trade' button (DEMO ONLY) —
smallest allowed BTCUSDT 1x isolated order with SL & TP, kill switch enforcement,
fail-close SL, Active Trades visibility, and Close Position flow."""

from __future__ import annotations

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.live_market import open_test_demo_trade
from app.config import get_settings
from app.db.models import Alert, Trade
from app.db.session import get_db
from app.execution.binance_demo import BinanceDemoExecutor, StopLossPlacementFailedError
from app.main import create_app
from app.risk.engine import reset_kill_switch, trigger_kill_switch
from app.safety import MARKET_TYPE_FUTURES


class _RecordingTestExchange:
    def __init__(self, fail_stop: bool = False) -> None:
        self.urls = {"api": {"fapiPrivate": "https://demo-fapi.binance.com/fapi/v1"}}
        self.fail_stop = fail_stop
        self.margin_calls: list[tuple[str, str]] = []
        self.leverage_calls: list[tuple[int, str]] = []
        self.orders: list[dict] = []

    def set_position_mode(self, _hedged, _sym): pass

    def set_margin_mode(self, mode, sym):
        self.margin_calls.append((mode, sym))

    def set_leverage(self, lev, sym):
        self.leverage_calls.append((int(lev), sym))

    def create_order(self, symbol, type, side, amount, price=None, params=None):
        self.orders.append(
            {"symbol": symbol, "type": type, "side": side, "amount": amount, "params": params}
        )
        if type == "STOP_MARKET":
            if self.fail_stop:
                raise RuntimeError("Simulated demo exchange SL failure")
            return {"id": f"sl-{len(self.orders)}"}
        if type == "TAKE_PROFIT_MARKET":
            return {"id": f"tp-{len(self.orders)}"}
        return {"id": f"mkt-{len(self.orders)}", "filled": amount}


def test_open_test_demo_trade_1x_isolated_sl_tp_and_fail_close(migrated_db) -> None:
    with Session(migrated_db) as session:
        fake_ex = _RecordingTestExchange(fail_stop=False)
        res = open_test_demo_trade(
            session,
            executor=BinanceDemoExecutor(MARKET_TYPE_FUTURES, exchange=fake_ex),
            mark_price_override=70_000.0,
            account_equity_override=10_000.0,
        )
        assert res["symbol"] == "BTCUSDT"
        assert res["market_type"] == MARKET_TYPE_FUTURES
        assert res["side"] == "long"
        assert res["leverage"] == 1
        assert res["qty"] == pytest.approx(0.002)  # smallest 0.001 step >= $105 min notional
        assert res["stop_loss"] == pytest.approx(70_000.0 * 0.98)
        assert res["take_profit"] == pytest.approx(70_000.0 * 1.03)
        assert res["liquidation_price"] < res["stop_loss"] < res["entry_price"] < res["take_profit"]
        assert res["risk_dollars"] <= 100.0  # strictly <= 1% of $10,000
        assert res["exchange_order_submitted"] is True

        assert fake_ex.margin_calls == [("isolated", "BTC/USDT:USDT")]
        assert fake_ex.leverage_calls == [(1, "BTC/USDT:USDT")]
        assert [o["type"] for o in fake_ex.orders] == ["market", "STOP_MARKET", "TAKE_PROFIT_MARKET"]

        # Duplicate open BTCUSDT blocked
        with pytest.raises(ValueError, match="already exists"):
            open_test_demo_trade(
                session,
                executor=BinanceDemoExecutor(MARKET_TYPE_FUTURES, exchange=fake_ex),
                mark_price_override=70_000.0,
                account_equity_override=10_000.0,
            )

    # Verify fail-close immediately closes the position if STOP_MARKET fails!
    with Session(migrated_db) as session:
        # Clear first open trade to test fail-close path cleanly
        for t in session.scalars(select(Trade).where(Trade.status == "open")).all():
            t.status = "closed"
        session.commit()

        fail_ex = _RecordingTestExchange(fail_stop=True)
        with pytest.raises(StopLossPlacementFailedError):
            open_test_demo_trade(
                session,
                executor=BinanceDemoExecutor(MARKET_TYPE_FUTURES, exchange=fail_ex),
                mark_price_override=70_000.0,
                account_equity_override=10_000.0,
            )
        # Entry + failed SL + immediate fail-close reduceOnly market sell
        assert [o["type"] for o in fail_ex.orders] == ["market", "STOP_MARKET", "market"]
        assert fail_ex.orders[2]["side"] == "sell"
        assert fail_ex.orders[2]["params"].get("reduceOnly") is True
        assert len(session.scalars(select(Trade).where(Trade.status == "open")).all()) == 0


def test_test_demo_trade_endpoint_auth_kill_switch_active_trades_and_close(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-demo-trade-pass-123")
    monkeypatch.setenv("JWT_SECRET_KEY", "test-demo-jwt-secret-key-0123456789abcdef")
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
            # 1. Login required
            assert client.post("/api/positions/test-demo-trade").status_code == 401

            tok = client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "test-demo-trade-pass-123"},
            ).json()["access_token"]
            headers = {"Authorization": f"Bearer {tok}"}

            # 2. Kill switch blocks test demo trade (409)
            with Session(migrated_db) as s:
                trigger_kill_switch(s, "BTCUSDT", MARKET_TYPE_FUTURES, "test_kill_active")
            r_killed = client.post("/api/positions/test-demo-trade", headers=headers)
            assert r_killed.status_code == 409
            assert "Kill switch" in r_killed.json()["detail"]

            # Reset kill switch -> test demo trade succeeds!
            with Session(migrated_db) as s:
                reset_kill_switch(s, "BTCUSDT", MARKET_TYPE_FUTURES)

            r_open = client.post("/api/positions/test-demo-trade", headers=headers)
            assert r_open.status_code == 200
            opened = r_open.json()
            assert opened["symbol"] == "BTCUSDT"
            assert opened["leverage"] == 1
            assert opened["stop_loss"] < opened["entry_price"] < opened["take_profit"]

            # 3. Appears immediately under Live Active Positions
            r_pos = client.get("/api/positions/live", headers=headers)
            assert r_pos.status_code == 200
            pos_list = r_pos.json()["positions"]
            assert len(pos_list) == 1
            assert pos_list[0]["symbol"] == "BTCUSDT"
            assert pos_list[0]["leverage"] == 1
            assert pos_list[0]["stop_loss"] == pytest.approx(opened["stop_loss"])
            assert pos_list[0]["take_profit"] == pytest.approx(opened["take_profit"])

            # 4. Duplicate blocked (409)
            assert client.post("/api/positions/test-demo-trade", headers=headers).status_code == 409

            # 5. Close cleanly via Close Position endpoint
            r_close = client.post(
                "/api/positions/BTCUSDT/usdtm_futures/close",
                json={"reason": "manual_close_test_demo_trade"},
                headers=headers,
            )
            assert r_close.status_code == 200
            assert r_close.json()["status"] == "closed"

            # Active Positions is now empty and alerts were recorded
            assert client.get("/api/positions/live", headers=headers).json()["count"] == 0
            with Session(migrated_db) as s:
                cats = {a.category for a in s.scalars(select(Alert)).all()}
                assert "test_demo_trade" in cats
                assert "manual_position_close" in cats
    finally:
        get_settings.cache_clear()
