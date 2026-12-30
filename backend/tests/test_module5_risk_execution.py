"""Tests for Module 5: Non-overridable RiskEngine, 1% risk invariance, 3% daily loss kill switch,
CCXT enable_demo_trading(True) host locks, fail-close exchange SL, and MQL5 EA demo order bridge."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import BotState, Mt5EaCommand, Trade
from app.db.session import get_db
from app.execution.binance_demo import (
    BinanceDemoExecutor,
    StopLossPlacementFailedError,
    build_binance_demo_client,
)
from app.execution.mt5_ea_executor import enqueue_mt5_demo_order
from app.main import create_app
from app.risk.engine import (
    AccountState,
    MarketSnapshot,
    OrderIntent,
    RiskEngine,
    get_or_create_bot_state,
    reset_kill_switch,
    trigger_kill_switch,
)
from app.safety import (
    ALLOWED_BINANCE_DEMO_HOSTS,
    MARKET_TYPE_FUTURES,
    MARKET_TYPE_MT5_DEMO,
    MARKET_TYPE_SPOT,
    SafetyViolationError,
)


def test_risk_engine_1pct_sizing_invariant_to_leverage_and_pre_liq_sl(migrated_db) -> None:
    engine = RiskEngine(sl_atr_mult=2.0)
    now = datetime(2026, 5, 10, 12, 0, tzinfo=timezone.utc)

    risks = []
    qtys = []
    with Session(migrated_db) as session:
        for lev in (1, 2, 3):
            sym = f"BTC{lev}USDT"
            get_or_create_bot_state(session, sym, MARKET_TYPE_FUTURES, leverage=lev)
            dec = engine.evaluate(
                session=session,
                intent=OrderIntent(symbol=sym, market_type=MARKET_TYPE_FUTURES, side="long", confidence=0.7),
                account=AccountState(equity=10_000.0, balance=10_000.0, day_start_equity=10_000.0),
                market=MarketSnapshot(price=50_000.0, atr_14=500.0, qty_step=0.001, min_qty=0.001),
                now_utc=now,
            )
            assert dec.approved is True
            assert dec.stop_loss == pytest.approx(49_000.0)
            assert dec.liquidation_price is not None and dec.stop_loss > dec.liquidation_price
            risks.append(dec.risk_amount)
            qtys.append(dec.qty)

    # 1% of $10,000 = $100; SL distance = $1,000 -> qty = 0.100 across 1x, 2x, 3x!
    assert qtys == pytest.approx([0.1, 0.1, 0.1])
    assert risks == pytest.approx([100.0, 100.0, 100.0])


def test_risk_engine_3pct_daily_loss_trips_persistent_kill_switch(migrated_db) -> None:
    engine = RiskEngine()
    now = datetime(2026, 5, 10, 14, 0, tzinfo=timezone.utc)

    with Session(migrated_db) as session:
        # 2.99% loss is still allowed
        dec_ok = engine.evaluate(
            session=session,
            intent=OrderIntent("BTCUSDT", MARKET_TYPE_FUTURES, "long", 0.65),
            account=AccountState(equity=9_701.0, balance=9_701.0, day_start_equity=10_000.0),
            market=MarketSnapshot(price=50_000.0, atr_14=400.0),
            now_utc=now,
        )
        assert dec_ok.approved is True
        assert dec_ok.kill_switch_tripped is False

        # 3.00% loss trips persistent kill switch in PostgreSQL
        dec_breach = engine.evaluate(
            session=session,
            intent=OrderIntent("BTCUSDT", MARKET_TYPE_FUTURES, "short", 0.8),
            account=AccountState(equity=9_700.0, balance=9_700.0, day_start_equity=10_000.0),
            market=MarketSnapshot(price=50_000.0, atr_14=400.0),
            now_utc=now,
        )
        assert dec_breach.approved is False
        assert dec_breach.kill_switch_tripped is True

        state = session.get(BotState, ("BTCUSDT", MARKET_TYPE_FUTURES))
        assert state is not None
        assert state.kill_switch_triggered is True
        assert state.running is False

        # Even if equity recovers, a fresh RiskEngine still blocks until explicit reset
        dec_still_blocked = RiskEngine().evaluate(
            session=session,
            intent=OrderIntent("BTCUSDT", MARKET_TYPE_FUTURES, "long", 0.9),
            account=AccountState(equity=10_500.0, balance=10_500.0, day_start_equity=10_000.0),
            market=MarketSnapshot(price=50_000.0, atr_14=400.0),
            now_utc=now,
        )
        assert dec_still_blocked.approved is False
        assert "kill_switch_active" in dec_still_blocked.reason

        reset_kill_switch(session, "BTCUSDT", MARKET_TYPE_FUTURES)
        dec_after_reset = RiskEngine().evaluate(
            session=session,
            intent=OrderIntent("BTCUSDT", MARKET_TYPE_FUTURES, "long", 0.9),
            account=AccountState(equity=10_500.0, balance=10_500.0, day_start_equity=10_000.0),
            market=MarketSnapshot(price=50_000.0, atr_14=400.0),
            now_utc=now,
        )
        assert dec_after_reset.approved is True


def test_risk_engine_blocks_spot_short_and_isolates_spot_vs_futures_kill_switch(migrated_db) -> None:
    engine = RiskEngine()
    with Session(migrated_db) as session:
        # Spot short rejected
        dec_spot_short = engine.evaluate(
            session=session,
            intent=OrderIntent("BTCUSDT", MARKET_TYPE_SPOT, "short", 0.9),
            account=AccountState(equity=10_000.0, balance=10_000.0, day_start_equity=10_000.0),
            market=MarketSnapshot(price=50_000.0, atr_14=500.0),
        )
        assert dec_spot_short.approved is False
        assert "long-only" in dec_spot_short.reason

        # Trigger kill switch on futures ONLY -> spot bot remains independent
        trigger_kill_switch(session, "BTCUSDT", MARKET_TYPE_FUTURES, "manual_test")
        dec_spot_long = engine.evaluate(
            session=session,
            intent=OrderIntent("BTCUSDT", MARKET_TYPE_SPOT, "long", 0.8),
            account=AccountState(equity=10_000.0, balance=10_000.0, day_start_equity=10_000.0),
            market=MarketSnapshot(price=50_000.0, atr_14=500.0),
        )
        assert dec_spot_long.approved is True
        assert dec_spot_long.leverage == 1
        assert dec_spot_long.margin_mode == "cash"


def test_ccxt_demo_client_uses_enable_demo_trading_and_allowlisted_hosts_only() -> None:
    for mtype in (MARKET_TYPE_FUTURES, MARKET_TYPE_SPOT):
        client = build_binance_demo_client(market_type=mtype, api_key="", api_secret="")
        urls = client.urls["api"]
        assert len(urls) > 0
        from urllib.parse import urlparse

        for u in urls.values():
            host = urlparse(u).hostname
            assert host in ALLOWED_BINANCE_DEMO_HOSTS
            assert "dapi" not in u
            assert "testnet.binance.vision" not in u


class _FakeDemoExchange:
    def __init__(self, fail_stop_order: bool = False, bad_url: bool = False) -> None:
        self.fail_stop_order = fail_stop_order
        self.urls = {
            "api": {
                "fapiPrivate": "https://fapi.binance.com/fapi/v1"
                if bad_url
                else "https://demo-fapi.binance.com/fapi/v1",
                "private": "https://demo-api.binance.com/api/v3",
            }
        }
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def set_position_mode(self, hedged: bool, symbol: str) -> None:
        self.calls.append(("set_position_mode", {"hedged": hedged, "symbol": symbol}))

    def set_margin_mode(self, mode: str, symbol: str) -> None:
        self.calls.append(("set_margin_mode", {"mode": mode, "symbol": symbol}))

    def set_leverage(self, leverage: int, symbol: str) -> None:
        self.calls.append(("set_leverage", {"leverage": leverage, "symbol": symbol}))

    def create_order(
        self,
        symbol: str,
        type: str,
        side: str,
        amount: float,
        price: float | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        params = params or {}
        self.calls.append(
            ("create_order", {"symbol": symbol, "type": type, "side": side, "amount": amount, "params": params})
        )
        if type in ("STOP_MARKET", "STOP_LOSS_LIMIT"):
            if self.fail_stop_order:
                raise RuntimeError("simulated_exchange_stop_rejected")
            return {"id": "sl-order-999", "status": "open"}
        return {"id": f"mkt-{len(self.calls)}", "average": 50_000.0, "filled": amount}


def test_binance_demo_executor_blocks_mainnet_and_enforces_fail_close_sl(migrated_db) -> None:
    # 1. Refuses any client pointing to mainnet
    with pytest.raises(SafetyViolationError):
        BinanceDemoExecutor(MARKET_TYPE_FUTURES, exchange=_FakeDemoExchange(bad_url=True))

    engine = RiskEngine()
    with Session(migrated_db) as session:
        dec = engine.evaluate(
            session=session,
            intent=OrderIntent("BTCUSDT", MARKET_TYPE_FUTURES, "long", 0.75),
            account=AccountState(equity=10_000.0, balance=10_000.0, day_start_equity=10_000.0),
            market=MarketSnapshot(price=50_000.0, atr_14=500.0),
        )
        assert dec.approved is True

        # 2. Happy path: sets one-way, isolated, 2x leverage, places entry + STOP_MARKET(reduceOnly=True)
        fake_ok = _FakeDemoExchange(fail_stop_order=False)
        executor_ok = BinanceDemoExecutor(MARKET_TYPE_FUTURES, exchange=fake_ok)
        trade = executor_ok.execute(session, dec)
        assert trade.status == "open"
        assert trade.stop_order_id == "sl-order-999"
        assert ("set_position_mode", {"hedged": False, "symbol": "BTC/USDT:USDT"}) in fake_ok.calls
        assert ("set_margin_mode", {"mode": "isolated", "symbol": "BTC/USDT:USDT"}) in fake_ok.calls
        assert ("set_leverage", {"leverage": 2, "symbol": "BTC/USDT:USDT"}) in fake_ok.calls

        # 3. Fail-close path: stop order fails -> MUST immediately market-close with reduceOnly=True!
        fake_fail = _FakeDemoExchange(fail_stop_order=True)
        executor_fail = BinanceDemoExecutor(MARKET_TYPE_FUTURES, exchange=fake_fail)
        with pytest.raises(StopLossPlacementFailedError):
            executor_fail.execute(session, dec)

        order_calls = [c[1] for c in fake_fail.calls if c[0] == "create_order"]
        assert len(order_calls) == 3  # 1: market buy, 2: STOP_MARKET (failed), 3: market sell reduceOnly
        assert order_calls[2]["type"] == "market"
        assert order_calls[2]["side"] == "sell"
        assert order_calls[2]["params"].get("reduceOnly") is True

        closed_trades = session.scalars(
            select(Trade).where(Trade.reason == "fail_close_stop_order_failed")
        ).all()
        assert len(closed_trades) == 1
        assert closed_trades[0].status == "closed"


def test_mql5_ea_order_queue_and_fail_close_result_flow(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MT5_EA_BRIDGE_TOKEN", "ea-exec-token")
    get_settings.cache_clear()

    app = create_app()

    def _override_db():
        with Session(migrated_db) as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    headers = {"X-MT5-Bridge-Token": "ea-exec-token"}

    try:
        with Session(migrated_db) as session:
            dec = RiskEngine().evaluate(
                session=session,
                intent=OrderIntent("XAUUSD", MARKET_TYPE_MT5_DEMO, "short", 0.8),
                account=AccountState(equity=10_000.0, balance=10_000.0, day_start_equity=10_000.0),
                market=MarketSnapshot(price=2650.0, atr_14=10.0),
            )
            assert dec.approved is True
            trade, cmd = enqueue_mt5_demo_order(session, dec)
            assert trade.status == "pending_ea"
            assert cmd.action == "open_short"
            cmd_id = cmd.id
            trade_id = trade.id

        with TestClient(app) as client:
            # Non-demo MT5 account refused with 403
            r_real = client.get(
                "/api/mt5-ea/commands/pending?account_trade_mode=2&symbol=XAUUSD", headers=headers
            )
            assert r_real.status_code == 403

            # Demo MT5 account retrieves command
            r_demo = client.get(
                "/api/mt5-ea/commands/pending?account_trade_mode=0&symbol=XAUUSD", headers=headers
            )
            assert r_demo.status_code == 200
            cmds = r_demo.json()["commands"]
            assert len(cmds) == 1 and cmds[0]["id"] == cmd_id

            # EA reports fail-close if SL wasn't confirmed
            r_res = client.post(
                f"/api/mt5-ea/commands/{cmd_id}/result",
                json={
                    "account_trade_mode": 0,
                    "status": "closed_fail_safe",
                    "broker_ticket": "MT5-777",
                    "filled_price": 2650.2,
                    "stop_order_confirmed": False,
                    "error_message": "stop_loss_not_confirmed_fail_closed",
                },
                headers=headers,
            )
            assert r_res.status_code == 200

        with Session(migrated_db) as session:
            t_db = session.get(Trade, trade_id)
            c_db = session.get(Mt5EaCommand, cmd_id)
            assert t_db is not None and t_db.status == "closed"
            assert t_db.reason == "fail_close_mt5_sl_not_confirmed"
            assert c_db is not None and c_db.status == "closed_fail_safe"
    finally:
        get_settings.cache_clear()
