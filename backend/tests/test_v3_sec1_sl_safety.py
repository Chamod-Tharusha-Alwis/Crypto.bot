"""Master Prompt v3 — Section 1 (Highest Priority): Stop-Loss Safety & Watchdog Tests.

1. Reproduces the BANANAUSDT startup false alarm (SL exists in Binance Algo Orders
   `/fapi/v1/openAlgoOrders` while `/fapi/v1/openOrders` is empty) -> verifies ZERO false alarm.
2. Genuine missing SL with safe mark price -> restores SL ONCE, updates DB, sends alert.
3. Genuine missing SL where mark ALREADY passed SL -> skips restore, closes reduce-only + CRITICAL alert.
4. Genuine missing SL where SL restore fails -> closes reduce-only immediately + CRITICAL alert.
5. Unprotected open position (both restore & close fail, or DB open trade without stop_order_id)
   -> System Health preflight turns Failed (`critical=True`) and blocks new entries!
6. Scheduler includes `sl_protection_watchdog_1m` running every 1 minute.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.db.models import Alert, Trade
from app.retraining.scheduler import create_weekly_scheduler
from app.runtime.preflight import run_system_preflight
from app.runtime.sl_watchdog import (
    set_last_sl_watchdog_report,
    verify_and_protect_open_positions,
)
from app.runtime.supervisor import fetch_demo_exchange_snapshots_safe
from app.safety import ACCOUNT_ENV_DEMO, MARKET_TYPE_FUTURES


class _FakeAlgoDemoExchange:
    urls = {"api": {"fapiPrivate": "https://demo-fapi.binance.com/fapi/v1"}}

    def __init__(
        self,
        positions: list[dict[str, Any]],
        standard_orders: list[dict[str, Any]] | None = None,
        algo_orders: list[dict[str, Any]] | None = None,
        fail_sl_restore: bool = False,
        fail_close: bool = False,
    ) -> None:
        self._positions = positions
        self._std = standard_orders or []
        self._algo = algo_orders or []
        self.fail_sl_restore = fail_sl_restore
        self.fail_close = fail_close
        self.options: dict[str, Any] = {}
        self.markets = {
            "BANANA/USDT:USDT": {
                "limits": {"amount": {"min": 0.1}, "cost": {"min": 5.0}},
                "precision": {"amount": 1, "price": 3},
            }
        }
        self.created_orders: list[dict[str, Any]] = []
        self.created_algos: list[dict[str, Any]] = []

    def load_markets(self) -> dict[str, Any]:
        return self.markets

    def price_to_precision(self, _sym: str, px: float) -> str:
        return f"{px:.3f}"

    def amount_to_precision(self, _sym: str, qty: float) -> str:
        return f"{qty:.1f}"

    def fetch_positions(self) -> list[dict[str, Any]]:
        return self._positions

    def fetch_open_orders(self) -> list[dict[str, Any]]:
        return self._std

    def fapiPrivateGetOpenAlgoOrders(self) -> list[dict[str, Any]]:
        return self._algo

    def cancel_all_orders(self, _sym: str) -> None:
        return None

    def create_order(
        self, symbol: str, type: str, side: str, amount: float, price=None, params=None
    ) -> dict[str, Any]:
        if type == "STOP_MARKET":
            if self.fail_sl_restore:
                raise RuntimeError("Simulated exchange SL restore failure")
            self.created_orders.append({"symbol": symbol, "type": type, "side": side, "amount": amount, "params": params})
            return {"id": f"restored_sl_{len(self.created_orders)}"}
        if type == "market":
            if self.fail_close:
                raise RuntimeError("Simulated reduce-only close failure")
            self.created_orders.append({"symbol": symbol, "type": type, "side": side, "amount": amount, "params": params})
            return {"id": f"close_{len(self.created_orders)}", "average": 19.0, "filled": amount}
        return {"id": "ord_x"}


def _seed_banana_trade(sess: Session, stop_loss: float = 19.5, stop_order_id: str | None = "algo_sl_1") -> Trade:
    tr = Trade(
        account_env=ACCOUNT_ENV_DEMO,
        symbol="BANANAUSDT",
        broker="binance_demo_usdtm_futures",
        market_type=MARKET_TYPE_FUTURES,
        leverage=3,
        selected_leverage=3,
        margin_mode="isolated",
        side="long",
        qty=2.0,
        entry_price=20.0,
        stop_loss=stop_loss,
        take_profit=21.2,
        stop_order_id=stop_order_id,
        status="open",
        strategy_name="ema_cross",
    )
    sess.add(tr)
    sess.commit()
    sess.refresh(tr)
    return tr


def test_sec1_bananaisdt_algo_sl_is_detected_zero_false_alarm(migrated_db, monkeypatch) -> None:
    """Reproduces the exact BANANAUSDT startup false alarm: SL sits in Binance Algo Orders,
    while /fapi/v1/openOrders is empty. Both fetch_demo_exchange_snapshots_safe and SL watchdog
    MUST recognize BANANAUSDT as protected."""
    set_last_sl_watchdog_report(None)
    fake_ex = _FakeAlgoDemoExchange(
        positions=[
            {
                "symbol": "BANANA/USDT:USDT",
                "side": "long",
                "contracts": 2.0,
                "entryPrice": 20.0,
                "markPrice": 20.1,
                "leverage": 3,
                "marginMode": "isolated",
                "info": {"symbol": "BANANAUSDT", "positionAmt": "2.0"},
            }
        ],
        standard_orders=[],  # Empty — just like Binance Demo!
        algo_orders=[
            {
                "algoId": "algo_sl_999",
                "symbol": "BANANAUSDT",
                "side": "SELL",
                "orderType": "STOP_MARKET",
                "triggerPrice": "19.500",
                "quantity": "2.0",
                "reduceOnly": "true",
            },
            {
                "algoId": "algo_tp_999",
                "symbol": "BANANAUSDT",
                "side": "SELL",
                "orderType": "TAKE_PROFIT_MARKET",
                "triggerPrice": "21.200",
                "quantity": "2.0",
                "reduceOnly": "true",
            },
        ],
    )

    # 1. Startup snapshot fetcher sees the Algo SL (no false alarm!)
    monkeypatch.setattr("app.runtime.supervisor.build_binance_demo_client", lambda market_type: fake_ex)
    monkeypatch.setenv("BINANCE_DEMO_API_KEY", "dummy_key_12345678")
    monkeypatch.setenv("BINANCE_DEMO_API_SECRET", "dummy_sec_12345678")
    from app.config import get_settings

    get_settings.cache_clear()
    pos_snaps, stop_snaps = fetch_demo_exchange_snapshots_safe(MARKET_TYPE_FUTURES)
    assert len(pos_snaps) == 1
    assert len(stop_snaps) == 1
    assert stop_snaps[0].symbol == "BANANAUSDT"
    assert stop_snaps[0].order_id == "algo_sl_999"

    # 2. Watchdog also sees BANANAUSDT protected and creates ZERO new orders
    with Session(migrated_db) as sess:
        _seed_banana_trade(sess, stop_order_id=None)
        rep = verify_and_protect_open_positions(sess, futures_exchange=fake_ex)
        assert rep["protected_symbols"] == ["BANANAUSDT"]
        assert rep["restored_symbols"] == []
        assert rep["closed_reduce_only_symbols"] == []
        assert rep["unprotected_positions"] == []
        assert fake_ex.created_orders == []


def test_sec1_missing_sl_restores_once_and_closes_when_price_passed_or_restore_fails(migrated_db) -> None:
    set_last_sl_watchdog_report(None)

    # Case A: Missing SL, mark ($20.1) is safely above SL ($19.5) -> restores SL ONCE + alerts
    with Session(migrated_db) as sess:
        tr = _seed_banana_trade(sess, stop_loss=19.5, stop_order_id=None)
        ex_restore = _FakeAlgoDemoExchange(
            positions=[
                {
                    "symbol": "BANANA/USDT:USDT",
                    "side": "long",
                    "contracts": 2.0,
                    "entryPrice": 20.0,
                    "markPrice": 20.1,
                    "leverage": 3,
                    "marginMode": "isolated",
                    "info": {"symbol": "BANANAUSDT", "positionAmt": "2.0"},
                }
            ],
            standard_orders=[],
            algo_orders=[],
        )
        rep = verify_and_protect_open_positions(sess, futures_exchange=ex_restore)
        assert rep["restored_symbols"] == ["BANANAUSDT"]
        assert rep["unprotected_positions"] == []
        assert len(ex_restore.created_orders) == 1
        assert ex_restore.created_orders[0]["type"] == "STOP_MARKET"
        sess.refresh(tr)
        assert tr.stop_order_id == "restored_sl_1"
        assert sess.query(Alert).filter(Alert.category == "stop_loss_restored").count() >= 1

    # Case B: Missing SL AND mark ($19.2) ALREADY passed SL ($19.5) -> close reduce-only immediately!
    with Session(migrated_db) as sess:
        sess.query(Trade).delete()
        sess.commit()
        tr2 = _seed_banana_trade(sess, stop_loss=19.5, stop_order_id=None)
        ex_passed = _FakeAlgoDemoExchange(
            positions=[
                {
                    "symbol": "BANANA/USDT:USDT",
                    "side": "long",
                    "contracts": 2.0,
                    "entryPrice": 20.0,
                    "markPrice": 19.2,  # ALREADY below SL 19.5!
                    "leverage": 3,
                    "marginMode": "isolated",
                    "info": {"symbol": "BANANAUSDT", "positionAmt": "2.0"},
                }
            ],
            standard_orders=[],
            algo_orders=[],
        )
        rep2 = verify_and_protect_open_positions(sess, futures_exchange=ex_passed)
        assert rep2["closed_reduce_only_symbols"] == ["BANANAUSDT"]
        assert rep2["restored_symbols"] == []
        assert len(ex_passed.created_orders) == 1
        assert ex_passed.created_orders[0]["type"] == "market"
        assert ex_passed.created_orders[0]["params"]["reduceOnly"] is True
        sess.refresh(tr2)
        assert tr2.status == "closed"
        assert tr2.reason == "sl_watchdog_price_past_sl_close"

    # Case C: Missing SL AND SL restore fails -> close reduce-only immediately!
    with Session(migrated_db) as sess:
        sess.query(Trade).delete()
        sess.commit()
        tr3 = _seed_banana_trade(sess, stop_loss=19.5, stop_order_id=None)
        ex_fail_restore = _FakeAlgoDemoExchange(
            positions=[
                {
                    "symbol": "BANANA/USDT:USDT",
                    "side": "long",
                    "contracts": 2.0,
                    "entryPrice": 20.0,
                    "markPrice": 20.1,
                    "leverage": 3,
                    "marginMode": "isolated",
                    "info": {"symbol": "BANANAUSDT", "positionAmt": "2.0"},
                }
            ],
            fail_sl_restore=True,
        )
        rep3 = verify_and_protect_open_positions(sess, futures_exchange=ex_fail_restore)
        assert rep3["closed_reduce_only_symbols"] == ["BANANAUSDT"]
        sess.refresh(tr3)
        assert tr3.status == "closed"
        assert tr3.reason == "sl_watchdog_restore_failed_close"


def test_sec1_unprotected_position_turns_system_health_failed_and_scheduler_runs_1m(migrated_db) -> None:
    set_last_sl_watchdog_report(None)

    with Session(migrated_db) as sess:
        _seed_banana_trade(sess, stop_loss=19.5, stop_order_id=None)
        ex_both_fail = _FakeAlgoDemoExchange(
            positions=[
                {
                    "symbol": "BANANA/USDT:USDT",
                    "side": "long",
                    "contracts": 2.0,
                    "entryPrice": 20.0,
                    "markPrice": 20.1,
                    "leverage": 3,
                    "marginMode": "isolated",
                    "info": {"symbol": "BANANAUSDT", "positionAmt": "2.0"},
                }
            ],
            fail_sl_restore=True,
            fail_close=True,
        )
        rep = verify_and_protect_open_positions(sess, futures_exchange=ex_both_fail)
        assert len(rep["unprotected_positions"]) == 1

        # System Health MUST turn Failed and block new entries!
        pf = run_system_preflight(sess, notify_on_critical=False)
        assert pf["overall_status"] == "Failed"
        assert pf["new_entries_blocked"] is True
        sl_check = next(c for c in pf["checks"] if c["id"] == "stop_loss_protection")
        assert sl_check["status"] == "Failed"
        assert sl_check["critical"] is True
        assert "BANANAUSDT" in sl_check["detail"]

    # Clean up global watchdog state
    set_last_sl_watchdog_report(None)

    # Scheduler MUST include the 1-minute SL watchdog job
    sched = create_weekly_scheduler()
    job = sched.get_job("sl_protection_watchdog_1m")
    assert job is not None
