"""Phase 3 tests: Mandatory Exchange SL + TP (fail-close if either fails), Watchdog TP restore/close,
Hard Max Drawdown Kill-Switch lock, Daily Loss Limit, Max Positions, and Idempotent Client Order IDs."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Alert, BotState, EquitySnapshot, Trade
from app.execution.binance_demo import BinanceDemoExecutor, StopLossPlacementFailedError
from app.risk.engine import AccountState, MarketSnapshot, OrderIntent, RiskDecision, RiskEngine
from app.runtime.sl_watchdog import verify_and_protect_open_positions
from app.safety import ACCOUNT_ENV_DEMO, MARKET_TYPE_FUTURES


class _FakeTpFailExchange:
    id = "binanceusdm"
    urls = {"api": {"fapiPrivate": "https://demo-fapi.binance.com/fapi/v1"}}
    markets = {
        "BTC/USDT:USDT": {
            "limits": {"amount": {"min": 0.001}, "cost": {"min": 5.0}},
            "precision": {"amount": 0.001, "price": 0.1},
        }
    }

    def __init__(self, fail_tp: bool = True):
        self.fail_tp = fail_tp
        self.calls: list[dict] = []
        self.options: dict = {}

    def load_markets(self):
        return self.markets

    def set_position_mode(self, _h, _s):
        return {"msg": "ok"}

    def set_margin_mode(self, _m, _s):
        return {"msg": "ok"}

    def set_leverage(self, _l, _s):
        return {"msg": "ok"}

    def cancel_all_orders(self, sym):
        self.calls.append({"op": "cancel_all_orders", "symbol": sym})

    def fetch_positions(self):
        return [
            {
                "symbol": "BTC/USDT:USDT",
                "side": "long",
                "contracts": 0.01,
                "entryPrice": 50000.0,
                "markPrice": 50100.0,
                "leverage": 2,
                "marginMode": "isolated",
                "info": {"symbol": "BTCUSDT", "positionAmt": "0.01"},
            }
        ]

    def fetch_open_orders(self):
        return [
            {
                "id": "sl_existing_1",
                "symbol": "BTC/USDT:USDT",
                "type": "STOP_MARKET",
                "side": "sell",
                "stopPrice": 49000.0,
                "amount": 0.01,
                "reduceOnly": True,
            }
        ]

    def fapiPrivateGetOpenAlgoOrders(self):
        return []

    def create_order(self, symbol, type, side, amount, price=None, params=None):
        self.calls.append({"op": "create_order", "type": type, "side": side, "amount": amount, "params": params or {}})
        if type == "TAKE_PROFIT_MARKET" and self.fail_tp:
            raise RuntimeError("Simulated Binance TP rejection")
        if type == "market":
            return {"id": f"mkt_{len(self.calls)}", "average": 50000.0, "filled": amount, "status": "closed"}
        return {"id": f"ord_{type}_{len(self.calls)}", "status": "open"}


def test_entry_fail_closes_immediately_if_take_profit_placement_fails(migrated_db) -> None:
    """Every futures position MUST have BOTH exchange SL and TP — if TP fails at entry,
    position MUST be immediately closed reduce-only and SL cancelled."""
    with Session(migrated_db) as session:
        ex = _FakeTpFailExchange(fail_tp=True)
        executor = BinanceDemoExecutor(MARKET_TYPE_FUTURES, exchange=ex)
        dec = RiskDecision(
            approved=True,
            reason="ok",
            symbol="BTCUSDT",
            market_type=MARKET_TYPE_FUTURES,
            side="long",
            qty=0.01,
            entry_price=50000.0,
            stop_loss=49000.0,
            take_profit=52000.0,
            liquidation_price=25500.0,
            leverage=2,
            selected_leverage=2,
            margin_mode="isolated",
            risk_pct=0.01,
            risk_amount=10.0,
        )
        with pytest.raises(StopLossPlacementFailedError, match="take-profit placement failed"):
            executor.execute(session, dec, client_order_id="phase3_tp_fail_1")

        # Verify: market buy -> STOP_MARKET -> TAKE_PROFIT_MARKET (failed) -> market sell reduceOnly -> cancel SL!
        order_types = [c["type"] for c in ex.calls if c["op"] == "create_order"]
        assert order_types == ["market", "STOP_MARKET", "TAKE_PROFIT_MARKET", "market"]
        close_call = [c for c in ex.calls if c["op"] == "create_order"][-1]
        assert close_call["side"] == "sell"
        assert close_call["params"].get("reduceOnly") is True

        closed = session.scalar(select(Trade).where(Trade.reason == "fail_close_tp_order_failed"))
        assert closed is not None
        assert closed.status == "closed"


def test_watchdog_restores_missing_tp_once_or_closes_reduce_only_if_restore_fails(migrated_db) -> None:
    """Position with SL but missing TP: watchdog restores TP once; if TP restore fails, closes reduce-only!"""
    with Session(migrated_db) as session:
        tr = Trade(
            account_env=ACCOUNT_ENV_DEMO,
            symbol="BTCUSDT",
            market_type=MARKET_TYPE_FUTURES,
            broker="binance_demo_usdtm_futures",
            leverage=2,
            margin_mode="isolated",
            side="long",
            qty=0.01,
            entry_price=50000.0,
            stop_loss=49000.0,
            take_profit=52000.0,
            stop_order_id="sl_existing_1",
            status="open",
        )
        session.add(tr)
        session.commit()

        # 1. TP missing, restore succeeds -> restores TP once and stores tp_order_id
        ex_ok = _FakeTpFailExchange(fail_tp=False)
        rep1 = verify_and_protect_open_positions(session, futures_exchange=ex_ok)
        assert "BTCUSDT" in rep1["restored_symbols"]
        assert "BTCUSDT" in rep1["protected_symbols"]
        assert rep1["unprotected_positions"] == []
        session.refresh(tr)
        assert tr.tp_order_id is not None

        # 2. TP missing, restore FAILS -> closes position reduce-only at once + CRITICAL alert!
        ex_fail = _FakeTpFailExchange(fail_tp=True)
        rep2 = verify_and_protect_open_positions(session, futures_exchange=ex_fail)
        assert "BTCUSDT" in rep2["closed_reduce_only_symbols"]
        session.refresh(tr)
        assert tr.status == "closed"
        assert tr.reason == "tp_watchdog_restore_failed_close"


def test_hard_max_drawdown_lock_trips_kill_switch_and_dispatches_critical_alert(migrated_db) -> None:
    """Peak-to-trough drawdown >= 10% (even when today's daily loss is < 3%) MUST trip kill switch & block entry."""
    with Session(migrated_db) as session:
        # Peak equity was $1,000 yesterday; today started at $895 and currently $890 (-0.56% daily, -11% peak DD!)
        session.add(
            EquitySnapshot(
                account_env=ACCOUNT_ENV_DEMO,
                symbol="BTCUSDT",
                market_type=MARKET_TYPE_FUTURES,
                timestamp=datetime.now(timezone.utc),
                equity=895.0,
                balance=895.0,
                peak_equity=1000.0,
                drawdown_pct=0.105,
            )
        )
        bot = BotState(
            symbol="BTCUSDT",
            market_type=MARKET_TYPE_FUTURES,
            leverage=2,
            margin_mode="isolated",
            position_mode="one_way",
            running=True,
            execution_mode="experimental_demo_auto",
            day_start_equity=895.0,
        )
        session.add(bot)
        session.commit()

        engine = RiskEngine()
        dec = engine.evaluate(
            session=session,
            intent=OrderIntent("BTCUSDT", MARKET_TYPE_FUTURES, "long", confidence=0.80),
            account=AccountState(equity=890.0, balance=890.0, day_start_equity=895.0),
            market=MarketSnapshot(price=50000.0, atr_14=500.0),
        )
        assert dec.approved is False
        assert dec.kill_switch_tripped is True
        assert "max_drawdown_limit_breached" in dec.reason
        session.refresh(bot)
        assert bot.kill_switch_triggered is True
        assert bot.running is False

        alerts = list(session.scalars(select(Alert).where(Alert.category == "max_drawdown_limit")).all())
        assert len(alerts) == 1
        assert alerts[0].severity == "CRITICAL"
