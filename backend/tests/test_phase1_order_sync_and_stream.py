"""Phase 1 tests: Binance Futures Demo Order Sync, User Data Stream (ALGO_UPDATE,
ORDER_TRADE_UPDATE, ACCOUNT_UPDATE), 1000CHEEMSUSDT TP reproduction, partial fills,
leftover Algo SL/TP cleanup, reduce-only Manual Close API-failure protection, and reconnect."""

from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy.orm import Session

from app.api.live_market import close_open_demo_position
from app.db.models import Trade
from app.execution.binance_demo import BinanceDemoExecutor, cancel_all_symbol_exit_orders
from app.runtime.reconciler import (
    ExchangePositionSnapshot,
    ExchangeStopOrderSnapshot,
    reconcile_positions_after_restart,
)
from app.runtime.user_stream import (
    BinanceDemoUserDataStream,
    process_user_data_event,
    reset_user_stream_status,
)
from app.safety import (
    ACCOUNT_ENV_DEMO,
    MARKET_TYPE_FUTURES,
    SafetyViolationError,
    assert_binance_demo_ws_url,
)


class _FakeAlgoDemoExchange:
    """Mock Binance Demo Futures exchange tracking reduceOnly, Algo cancels, and API failure modes."""

    id = "binanceusdm"
    urls = {
        "api": {
            "fapiPublic": "https://demo-fapi.binance.com/fapi/v1",
            "fapiPrivate": "https://demo-fapi.binance.com/fapi/v1",
        }
    }
    markets = {
        "1000CHEEMS/USDT:USDT": {"symbol": "1000CHEEMS/USDT:USDT"},
        "BTC/USDT:USDT": {"symbol": "BTC/USDT:USDT"},
    }

    def __init__(self, fail_close: bool = False, partial_close_qty: float | None = None):
        self.fail_close = fail_close
        self.partial_close_qty = partial_close_qty
        self.call_log: list[tuple[str, dict]] = []
        self.open_algo_orders: list[dict] = [
            {"algoId": "algo_sl_999", "symbol": "1000CHEEMSUSDT", "type": "STOP_MARKET"}
        ]

    def load_markets(self):
        return self.markets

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
            }
        ]

    def create_order(self, symbol, type, side, amount, price=None, params=None):
        self.call_log.append(
            ("create_order", {"symbol": symbol, "type": type, "side": side, "amount": amount, "params": params or {}})
        )
        if self.fail_close:
            raise TimeoutError("Binance Demo 503 Service Unavailable")
        if self.partial_close_qty is not None:
            return {
                "id": "close_partial_1",
                "average": 50200.0,
                "filled": self.partial_close_qty,
                "status": "partially_filled",
                "fee": {"cost": 0.05},
            }
        return {
            "id": "close_full_1",
            "average": 50200.0,
            "filled": amount,
            "status": "closed",
            "fee": {"cost": 0.10},
        }

    def cancel_all_orders(self, symbol):
        self.call_log.append(("cancel_all_orders", {"symbol": symbol}))
        return {"code": 200}

    def fapiPrivateGetOpenAlgoOrders(self, params=None):
        return list(self.open_algo_orders)

    def fapiPrivateDeleteAlgoOrder(self, params=None):
        self.call_log.append(("delete_algo_order", dict(params or {})))
        self.open_algo_orders = [
            o for o in self.open_algo_orders if str(o["algoId"]) != str((params or {}).get("algoId"))
        ]
        return {"code": 200}


def test_1000cheems_algo_tp_hit_closes_trade_and_cancels_leftover_sl(migrated_db) -> None:
    """Reproduces the exact 1000CHEEMSUSDT bug (sold 178038 @ 0.0002847 on 2027-01-02 02:09:01 UTC):
    ALGO_UPDATE + ORDER_TRADE_UPDATE must immediately close the trade with exact exit price & PnL
    and cancel the leftover Algo SL order so it NEVER remains stuck as db_only."""
    reset_user_stream_status()
    ex = _FakeAlgoDemoExchange()

    with Session(migrated_db) as session:
        tr = Trade(
            account_env=ACCOUNT_ENV_DEMO,
            symbol="1000CHEEMSUSDT",
            market_type=MARKET_TYPE_FUTURES,
            broker="binance_demo_usdtm_futures",
            leverage=3,
            selected_leverage=3,
            margin_mode="isolated",
            side="long",
            qty=178038.0,
            entry_price=0.0002750,
            stop_loss=0.0002680,
            take_profit=0.0002847,
            stop_order_id="algo_sl_999",
            fee=0.0200,
            status="open",
            reason="risk_approved_demo_entry",
        )
        session.add(tr)
        session.commit()

        # 1. Binance Algo Service pushes ALGO_UPDATE when TP triggers
        r_algo = process_user_data_event(
            session,
            {
                "e": "ALGO_UPDATE",
                "E": 1798855741000,
                "T": 1798855741000,
                "o": {
                    "s": "1000CHEEMSUSDT",
                    "aid": "algo_tp_777",
                    "X": "TRIGGERED",
                    "o": "TAKE_PROFIT_MARKET",
                    "S": "SELL",
                    "tp": "0.0002847",
                },
            },
            exchange=ex,
        )
        assert r_algo["action"] == "algo_triggered"

        # 2. Matching engine executes child MARKET sell of 178038 @ 0.0002847
        r_fill = process_user_data_event(
            session,
            {
                "e": "ORDER_TRADE_UPDATE",
                "E": 1798855741500,
                "T": 1798855741500,
                "o": {
                    "s": "1000CHEEMSUSDT",
                    "S": "SELL",
                    "o": "MARKET",
                    "ot": "TAKE_PROFIT_MARKET",
                    "x": "TRADE",
                    "X": "FILLED",
                    "l": "178038",
                    "L": "0.0002847",
                    "z": "178038",
                    "ap": "0.0002847",
                    "rp": "1.7269686",
                    "n": "0.020275",
                    "R": True,
                    "T": 1798855741500,
                },
            },
            exchange=ex,
        )
        assert r_fill["action"] == "trade_closed"
        assert r_fill["reason"] == "take_profit_filled"

        session.refresh(tr)
        assert tr.status == "closed"
        assert tr.exit_price == pytest.approx(0.0002847, rel=1e-6)
        assert tr.reason == "take_profit_filled"
        assert tr.pnl is not None and tr.pnl > 1.65
        assert tr.fee == pytest.approx(0.040275, abs=1e-5)
        # Leftover Algo SL order MUST have been cancelled!
        assert any(c[0] == "delete_algo_order" and c[1].get("algoId") == "algo_sl_999" for c in ex.call_log)
        assert len(ex.open_algo_orders) == 0


def test_sl_hit_and_partial_fills_via_order_trade_update_and_reconciler(migrated_db) -> None:
    """Partial fills reduce DB qty and keep trade OPEN; final SL fill closes trade & cancels leftover TP."""
    ex = _FakeAlgoDemoExchange()
    ex.open_algo_orders = [{"algoId": "algo_tp_111", "symbol": "BTCUSDT", "type": "TAKE_PROFIT_MARKET"}]

    with Session(migrated_db) as session:
        tr = Trade(
            account_env=ACCOUNT_ENV_DEMO,
            symbol="BTCUSDT",
            market_type=MARKET_TYPE_FUTURES,
            broker="binance_demo_usdtm_futures",
            leverage=2,
            margin_mode="isolated",
            side="long",
            qty=0.010,
            entry_price=50000.0,
            stop_loss=49000.0,
            take_profit=52000.0,
            status="open",
        )
        session.add(tr)
        session.commit()

        # Partial fill of 0.004 out of 0.010
        r_p1 = process_user_data_event(
            session,
            {
                "e": "ORDER_TRADE_UPDATE",
                "o": {
                    "s": "BTCUSDT",
                    "S": "SELL",
                    "o": "MARKET",
                    "ot": "STOP_MARKET",
                    "x": "TRADE",
                    "X": "PARTIALLY_FILLED",
                    "l": "0.004",
                    "L": "49000.0",
                    "z": "0.004",
                    "ap": "49000.0",
                    "rp": "-4.0",
                    "n": "0.08",
                    "R": True,
                },
            },
            exchange=ex,
        )
        assert r_p1["action"] == "partial_fill_synced"
        session.refresh(tr)
        assert tr.status == "open"
        assert tr.qty == pytest.approx(0.006, abs=1e-7)
        # Leftover TP NOT cancelled yet because 0.006 is still open!
        assert len(ex.open_algo_orders) == 1

        # Final fill of remaining 0.006 on SL
        r_p2 = process_user_data_event(
            session,
            {
                "e": "ORDER_TRADE_UPDATE",
                "o": {
                    "s": "BTCUSDT",
                    "S": "SELL",
                    "o": "MARKET",
                    "ot": "STOP_MARKET",
                    "x": "TRADE",
                    "X": "FILLED",
                    "l": "0.006",
                    "L": "48990.0",
                    "z": "0.010",
                    "ap": "48994.0",
                    "rp": "-6.06",
                    "n": "0.12",
                    "R": True,
                },
            },
            exchange=ex,
        )
        assert r_p2["action"] == "trade_closed"
        assert r_p2["reason"] == "stop_loss_filled"
        session.refresh(tr)
        assert tr.status == "closed"
        assert tr.pnl == pytest.approx(-10.26, abs=0.01)
        assert len(ex.open_algo_orders) == 0


def test_manual_close_is_reduce_only_and_api_failure_never_marks_db_closed(migrated_db) -> None:
    """1. API failure during manual close MUST leave DB trade OPEN and MUST NOT cancel SL/TP prematurely.
    2. Successful manual close sends reduceOnly=True FIRST, then cancels leftover Algo+standard orders."""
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
            stop_order_id="algo_sl_btc",
            status="open",
        )
        session.add(tr)
        session.commit()

        # 1. Failing exchange API -> raises RuntimeError, DB stays OPEN, SL NOT cancelled!
        bad_ex = _FakeAlgoDemoExchange(fail_close=True)
        bad_ex.open_algo_orders = [{"algoId": "algo_sl_btc", "symbol": "BTCUSDT", "type": "STOP_MARKET"}]
        with pytest.raises(RuntimeError, match="Position remains OPEN"):
            close_open_demo_position(
                session,
                symbol="BTCUSDT",
                market_type=MARKET_TYPE_FUTURES,
                futures_exchange=bad_ex,
            )
        session.refresh(tr)
        assert tr.status == "open"
        assert len(bad_ex.open_algo_orders) == 1  # SL still intact on exchange!

        # 2. Succeeding exchange API -> sends reduceOnly=True FIRST, then cancels Algo+standard SL/TP
        ok_ex = _FakeAlgoDemoExchange(fail_close=False)
        ok_ex.open_algo_orders = [{"algoId": "algo_sl_btc", "symbol": "BTCUSDT", "type": "STOP_MARKET"}]
        res = close_open_demo_position(
            session,
            symbol="BTCUSDT",
            market_type=MARKET_TYPE_FUTURES,
            futures_exchange=ok_ex,
        )
        assert res["status"] == "closed"
        assert res["exchange_order_submitted"] is True
        # First call MUST be create_order with reduceOnly=True BEFORE any cancel!
        assert ok_ex.call_log[0][0] == "create_order"
        assert ok_ex.call_log[0][1]["params"].get("reduceOnly") is True
        assert any(c[0] == "delete_algo_order" for c in ok_ex.call_log[1:])
        assert len(ok_ex.open_algo_orders) == 0


def test_account_update_flat_and_reconciler_1m_partial_and_flat_cleanup(migrated_db) -> None:
    """ACCOUNT_UPDATE pa=0 and periodic reconciliation both close flat trades and sync partial fills."""
    cancelled_syms: list[str] = []

    with Session(migrated_db) as session:
        t_flat = Trade(
            account_env=ACCOUNT_ENV_DEMO,
            symbol="1000CHEEMSUSDT",
            market_type=MARKET_TYPE_FUTURES,
            broker="binance_demo_usdtm_futures",
            leverage=2,
            margin_mode="isolated",
            side="long",
            qty=178038.0,
            entry_price=0.0002750,
            stop_loss=0.0002680,
            status="open",
        )
        t_partial = Trade(
            account_env=ACCOUNT_ENV_DEMO,
            symbol="ETHUSDT",
            market_type=MARKET_TYPE_FUTURES,
            broker="binance_demo_usdtm_futures",
            leverage=3,
            margin_mode="isolated",
            side="long",
            qty=1.0,
            entry_price=3000.0,
            stop_loss=2900.0,
            status="open",
        )
        session.add_all([t_flat, t_partial])
        session.commit()

        rep = reconcile_positions_after_restart(
            session=session,
            market_type=MARKET_TYPE_FUTURES,
            exchange_positions=[
                ExchangePositionSnapshot(
                    symbol="ETHUSDT", side="long", qty=0.6, entry_price=3000.0, leverage=3
                )
            ],
            exchange_stop_orders=[
                ExchangeStopOrderSnapshot(order_id="sl_eth_1", symbol="ETHUSDT", stop_price=2900.0, qty=0.6)
            ],
            cancel_symbol_orders_fn=lambda sym: cancelled_syms.append(sym),
        )
        assert "1000CHEEMSUSDT" in rep.closed_in_db
        assert "1000CHEEMSUSDT" in cancelled_syms
        assert any("ETHUSDT:1.000000->0.600000" in x for x in rep.partial_fills_synced)
        session.refresh(t_flat)
        session.refresh(t_partial)
        assert t_flat.status == "closed"
        assert t_partial.status == "open"
        assert t_partial.qty == pytest.approx(0.6, abs=1e-7)

        # Now ACCOUNT_UPDATE reports ETHUSDT pa=0 -> closes cleanly & cancels leftovers
        r_acc = process_user_data_event(
            session,
            {"e": "ACCOUNT_UPDATE", "a": {"P": [{"s": "ETHUSDT", "pa": "0", "ep": "0"}]}},
            cancel_leftover_fn=lambda _ex, _ccxt, sym: cancelled_syms.append(f"acc:{sym}"),
        )
        assert "ETHUSDT" in r_acc["closed_symbols"]
        assert "acc:ETHUSDT" in cancelled_syms


def test_user_data_stream_demo_ws_lock_listen_key_keepalive_and_expired_event(migrated_db) -> None:
    """Mainnet WS is strictly blocked; demo listenKey POST/PUT & listenKeyExpired reconnect work."""
    with pytest.raises(SafetyViolationError):
        assert_binance_demo_ws_url("wss://fstream.binance.com/ws/abc")
    with pytest.raises(SafetyViolationError):
        assert_binance_demo_ws_url("wss://testnet.binancefuture.com/ws/abc")
    assert_binance_demo_ws_url("wss://demo-fstream.binance.com/ws/abc")

    methods_seen: list[str] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        methods_seen.append(req.method)
        if req.method == "POST":
            return httpx.Response(200, json={"listenKey": "demo_lk_12345"})
        if req.method == "PUT":
            return httpx.Response(200, json={})
        return httpx.Response(404)

    stream = BinanceDemoUserDataStream(api_key="demo_key_only")
    with httpx.Client(transport=httpx.MockTransport(_handler)) as mock_http:
        lk = stream.create_listen_key(client=mock_http)
        assert lk == "demo_lk_12345"
        assert stream.keepalive_listen_key(client=mock_http) is True
    assert methods_seen == ["POST", "PUT"]

    with Session(migrated_db) as session:
        res = process_user_data_event(session, {"e": "listenKeyExpired"})
        assert res["action"] == "reconnect_required"
