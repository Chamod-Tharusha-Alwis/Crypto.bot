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


@pytest.mark.live_binance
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

            # 6. Exchange errors return a clean 502 JSON error message (NEVER raw 500)
            import app.api.dashboard as dash_mod

            def _raise_exchange_err(_db):
                raise StopLossPlacementFailedError("Exchange stop-loss rejected; position immediately closed.")

            monkeypatch.setattr(dash_mod, "open_test_demo_trade", _raise_exchange_err)
            r_err = client.post("/api/positions/test-demo-trade", headers=headers)
            assert r_err.status_code == 502
            assert "fail-closed" in r_err.json()["detail"].lower()
    finally:
        get_settings.cache_clear()


def test_executor_loads_markets_before_configure_and_fail_closes_on_post_fill_sl_violation(
    migrated_db,
) -> None:
    """Reproduces the exact live-server 'binanceusdm markets not loaded' error and verifies:
    1) load_markets() is called BEFORE set_position_mode/set_margin_mode/set_leverage.
    2) If actual fill price violates post-fill SL-before-liquidation check, position is
       immediately fail-closed (reduceOnly market sell) so NO position is left without SL."""
    import ccxt

    class _StrictMarketsExchange:
        def __init__(self, bad_fill_price: float | None = None) -> None:
            self.id = "binanceusdm"
            self.urls = {"api": {"fapiPrivate": "https://demo-fapi.binance.com/fapi/v1"}}
            self.markets = None
            self.bad_fill_price = bad_fill_price
            self.load_calls = 0
            self.orders: list[dict] = []

        def load_markets(self):
            self.load_calls += 1
            self.markets = {"BTC/USDT:USDT": {"symbol": "BTC/USDT:USDT"}}
            return self.markets

        def _require_markets(self):
            if not self.markets:
                raise ccxt.ExchangeError("binanceusdm markets not loaded")

        def set_position_mode(self, _h, _s):
            self._require_markets()

        def set_margin_mode(self, _m, _s):
            self._require_markets()

        def set_leverage(self, _l, _s):
            self._require_markets()

        def create_order(self, symbol, type, side, amount, price=None, params=None):
            self._require_markets()
            self.orders.append({"type": type, "side": side, "amount": amount, "params": params})
            if type == "STOP_MARKET":
                return {"id": "sl-ok"}
            if type == "TAKE_PROFIT_MARKET":
                return {"id": "tp-ok"}
            fill = self.bad_fill_price if (self.bad_fill_price and side == "buy") else 70_000.0
            return {"id": f"mkt-{len(self.orders)}", "filled": amount, "average": fill}

    with Session(migrated_db) as session:
        # 1. Strict exchange requiring load_markets() succeeds cleanly!
        ex_ok = _StrictMarketsExchange()
        res = open_test_demo_trade(
            session,
            executor=BinanceDemoExecutor(MARKET_TYPE_FUTURES, exchange=ex_ok),
            mark_price_override=70_000.0,
            account_equity_override=10_000.0,
        )
        assert ex_ok.load_calls == 1
        assert res["status"] == "open"

        # Close that trade cleanly (also calls _ensure_markets_loaded)
        for t in session.scalars(select(Trade).where(Trade.status == "open")).all():
            t.status = "closed"
        session.commit()

        # 2. Extreme entry fill slippage below SL (65,000 < SL 68,600) MUST trigger fail-close!
        ex_slip = _StrictMarketsExchange(bad_fill_price=65_000.0)
        with pytest.raises(StopLossPlacementFailedError):
            open_test_demo_trade(
                session,
                executor=BinanceDemoExecutor(MARKET_TYPE_FUTURES, exchange=ex_slip),
                mark_price_override=70_000.0,
                account_equity_override=10_000.0,
            )
        assert [o["type"] for o in ex_slip.orders] == ["market", "market"]
        assert ex_slip.orders[1]["side"] == "sell"
        assert ex_slip.orders[1]["params"].get("reduceOnly") is True
        assert len(session.scalars(select(Trade).where(Trade.status == "open")).all()) == 0
