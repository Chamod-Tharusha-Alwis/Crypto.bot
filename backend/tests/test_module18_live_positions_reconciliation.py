"""Module 18 Tests: Live Active Positions Reconciliation (DB+exchange, exchange_only orphan,
stale closed DB row not hiding live Binance Demo position, manual close of exchange_only,
KPI count alignment, and account_env demo/real isolation)."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api import live_market
from app.api.live_market import (
    close_open_demo_position,
    fetch_live_account_summary,
    fetch_live_positions,
)
from app.config import get_settings
from app.db.models import Alert, SystemLog, Trade
from app.db.session import get_db
from app.main import create_app
from app.runtime.reconciler import (
    ExchangePositionSnapshot,
    ExchangeStopOrderSnapshot,
    normalize_exchange_symbol,
    reconcile_positions_after_restart,
)
from app.safety import ACCOUNT_ENV_DEMO, ACCOUNT_ENV_REAL, MARKET_TYPE_FUTURES


class _FakeDemoFuturesExchange:
    """Simulates CCXT binanceusdm with enable_demo_trading(True) on demo-fapi.binance.com."""

    def __init__(self, positions: list[dict], open_orders: list[dict] | None = None) -> None:
        self.urls = {"api": {"fapiPrivate": "https://demo-fapi.binance.com/fapi/v1"}}
        self.options: dict = {}
        self.markets = {"BTC/USDT:USDT": {"id": "BTCUSDT", "symbol": "BTC/USDT:USDT"}}
        self._positions = positions
        self._open_orders = open_orders or []
        self.cancelled_symbols: list[str] = []
        self.created_orders: list[dict] = []

    def load_markets(self):
        return self.markets

    def fetch_positions(self):
        return list(self._positions)

    def fetch_open_orders(self, symbol=None):
        return list(self._open_orders)

    def fetch_balance(self):
        info_positions = []
        total_unr = 0.0
        total_init = 0.0
        for p in self._positions:
            amt = float(p.get("contracts") or 0.0)
            if p.get("side") == "short":
                amt = -amt
            unr = float(p.get("unrealizedPnl") or 0.0)
            im = float(p.get("initialMargin") or 0.0)
            total_unr += unr
            total_init += im
            info_positions.append(
                {
                    "symbol": normalize_exchange_symbol(p.get("symbol")),
                    "positionAmt": str(amt),
                    "unrealizedProfit": str(unr),
                }
            )
        return {
            "USDT": {"free": 4900.0, "total": 5000.0, "used": total_init},
            "info": {
                "availableBalance": "4900.0",
                "totalWalletBalance": "5000.0",
                "totalMarginBalance": str(5000.0 + total_unr),
                "totalUnrealizedProfit": str(total_unr),
                "totalInitialMargin": str(total_init),
                "positions": info_positions,
            },
        }

    def cancel_all_orders(self, symbol):
        self.cancelled_symbols.append(symbol)
        self._open_orders = []
        return []

    def create_order(self, symbol, type, side, amount, price=None, params=None):
        rec = {
            "symbol": symbol,
            "type": type,
            "side": side,
            "amount": amount,
            "params": params,
        }
        self.created_orders.append(rec)
        # Closing order flattens the mock position
        if params and params.get("reduceOnly"):
            norm = normalize_exchange_symbol(symbol)
            self._positions = [
                p for p in self._positions if normalize_exchange_symbol(p.get("symbol")) != norm
            ]
        return {"id": f"close-{len(self.created_orders)}", "average": 49_000.0, "filled": amount}


def _make_client(migrated_db, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "aegis-recon-pass-99")
    monkeypatch.setenv("JWT_SECRET_KEY", "aegis-recon-jwt-secret-0123456789abcdef01")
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


def test_symbol_normalization_and_db_plus_exchange_match_with_real_isolation(migrated_db) -> None:
    assert normalize_exchange_symbol("BTC/USDT:USDT") == "BTCUSDT"
    assert normalize_exchange_symbol("eth/usdt") == "ETHUSDT"
    assert normalize_exchange_symbol("SOLUSDT") == "SOLUSDT"

    fake_ex = _FakeDemoFuturesExchange(
        positions=[
            {
                "symbol": "BTC/USDT:USDT",
                "side": "long",
                "contracts": 0.003,
                "entryPrice": 48_662.1,
                "markPrice": 48_993.75,
                "unrealizedPnl": 0.9949572,
                "leverage": 2,
                "marginMode": "isolated",
                "initialMargin": 72.993,
                "liquidationPrice": 24_500.0,
            }
        ],
        open_orders=[
            {
                "id": "sl-demo-1",
                "symbol": "BTC/USDT:USDT",
                "type": "STOP_MARKET",
                "stopPrice": 47_688.85,
                "amount": 0.003,
            }
        ],
    )

    with Session(migrated_db) as s:
        # Demo open trade matching BTC/USDT:USDT
        s.add(
            Trade(
                account_env=ACCOUNT_ENV_DEMO,
                symbol="BTCUSDT",
                broker="binance_demo_usdtm_futures",
                market_type=MARKET_TYPE_FUTURES,
                leverage=2,
                selected_leverage=2,
                margin_mode="isolated",
                side="long",
                qty=0.003,
                entry_price=48_662.1,
                stop_loss=47_688.85,
                stop_order_id="sl-demo-1",
                status="open",
            )
        )
        # Real open trade MUST NOT leak into demo /api/positions/live or /api/account/summary!
        s.add(
            Trade(
                account_env=ACCOUNT_ENV_REAL,
                symbol="ETHUSDT",
                broker="binance_real_usdtm_futures",
                market_type=MARKET_TYPE_FUTURES,
                leverage=2,
                selected_leverage=2,
                margin_mode="isolated",
                side="long",
                qty=0.02,
                entry_price=3_000.0,
                stop_loss=2_900.0,
                status="open",
            )
        )
        s.commit()

        positions = fetch_live_positions(
            s, mark_prices_override={"BTCUSDT": 48_993.75}, futures_exchange=fake_ex
        )
        assert len(positions) == 1
        assert positions[0]["symbol"] == "BTCUSDT"
        assert positions[0]["source"] == "db+exchange"
        assert positions[0]["qty"] == pytest.approx(0.003)
        assert positions[0]["stop_order_id"] == "sl-demo-1"

        summary = fetch_live_account_summary(s, futures_exchange=fake_ex)
        assert summary["open_positions_count"] == len(positions) == 1


def test_exchange_only_orphan_and_stale_closed_db_row_surfaced_and_manual_closed(
    migrated_db,
) -> None:
    """Reproduces the exact live-server bug: Binance Demo has an active BTC/USDT:USDT long
    while PostgreSQL only has a stale CLOSED row (no open row). Must appear as exchange_only,
    match KPI count 1:1, and close cleanly with SL cleanup & audit trail."""
    fake_ex = _FakeDemoFuturesExchange(
        positions=[
            {
                "symbol": "BTC/USDT:USDT",
                "side": "long",
                "contracts": 0.003,
                "entryPrice": 48_662.1,
                "markPrice": 48_993.75,
                "unrealizedPnl": 0.9949572,
                "leverage": 1,
                "marginMode": "isolated",
                "initialMargin": 145.9863,
                "liquidationPrice": 2_000.0,
            }
        ],
        open_orders=[
            {
                "id": "orphan-sl-9",
                "symbol": "BTC/USDT:USDT",
                "type": "STOP_MARKET",
                "stopPrice": 47_688.85,
                "amount": 0.003,
            }
        ],
    )

    with Session(migrated_db) as s:
        # Stale closed DB row for BTCUSDT MUST NOT hide the active exchange position!
        s.add(
            Trade(
                account_env=ACCOUNT_ENV_DEMO,
                symbol="BTCUSDT",
                broker="binance_demo_usdtm_futures",
                market_type=MARKET_TYPE_FUTURES,
                leverage=1,
                selected_leverage=1,
                margin_mode="isolated",
                side="long",
                qty=0.003,
                entry_price=48_662.1,
                exit_price=48_700.0,
                stop_loss=47_688.85,
                status="closed",
                reason="stale_db_closed_row",
                closed_at=datetime.now(timezone.utc),
            )
        )
        s.commit()

        # 1. /api/positions/live surfaces exchange_only row
        positions = fetch_live_positions(s, futures_exchange=fake_ex)
        assert len(positions) == 1
        pos = positions[0]
        assert pos["symbol"] == "BTCUSDT"
        assert pos["source"] == "exchange_only"
        assert pos["side"] == "long"
        assert pos["qty"] == pytest.approx(0.003)
        assert pos["entry_price"] == pytest.approx(48_662.1)
        assert pos["unrealized_pnl_usdt"] == pytest.approx(0.995, abs=1e-3)
        assert pos["stop_loss"] == pytest.approx(47_688.85)
        assert pos["stop_order_id"] == "orphan-sl-9"

        # 2. KPI summary count matches reconciled positions list 1:1
        summary = fetch_live_account_summary(s, futures_exchange=fake_ex)
        assert summary["open_positions_count"] == 1

        # 3. Manual close works on exchange_only position (cleans SL + reduceOnly market close + audit)
        res = close_open_demo_position(
            s,
            symbol="BTC/USDT:USDT",
            market_type=MARKET_TYPE_FUTURES,
            reason="manual_orphan_close",
            mark_price_override=49_000.0,
            futures_exchange=fake_ex,
        )
        assert res["status"] == "closed"
        assert res["source"] == "exchange_only"
        assert res["exchange_order_submitted"] is True
        assert fake_ex.cancelled_symbols  # SL cleanup executed
        assert any(
            o["type"] == "market" and o["side"] == "sell" and (o["params"] or {}).get("reduceOnly")
            for o in fake_ex.created_orders
        )
        assert fetch_live_positions(s, futures_exchange=fake_ex) == []
        assert any(a.category == "manual_position_close" for a in s.scalars(select(Alert)).all())
        assert any(l.module == "positions" for l in s.scalars(select(SystemLog)).all())


def test_positions_live_and_reconcile_endpoints_with_ccxt_symbol_format(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify GET /api/positions/live and POST /api/positions/reconcile end-to-end with JWT auth."""
    fake_ex = _FakeDemoFuturesExchange(
        positions=[
            {
                "symbol": "BTC/USDT:USDT",
                "side": "long",
                "contracts": 0.003,
                "entryPrice": 48_662.1,
                "markPrice": 48_993.75,
                "unrealizedPnl": 0.9949572,
                "leverage": 1,
                "marginMode": "isolated",
                "initialMargin": 145.9863,
            }
        ],
        open_orders=[
            {
                "id": "sl-rec-1",
                "symbol": "BTC/USDT:USDT",
                "type": "STOP_MARKET",
                "stopPrice": 47_688.85,
                "amount": 0.003,
            }
        ],
    )

    monkeypatch.setattr(live_market, "build_binance_demo_client", lambda market_type=MARKET_TYPE_FUTURES: fake_ex)
    monkeypatch.setattr(
        "app.runtime.supervisor.fetch_demo_exchange_snapshots_safe",
        lambda market_type=MARKET_TYPE_FUTURES: (
            [ExchangePositionSnapshot("BTC/USDT:USDT", "long", 0.003, 48_662.1, leverage=1)],
            [ExchangeStopOrderSnapshot("sl-rec-1", "BTC/USDT:USDT", 47_688.85, 0.003)],
        ),
    )

    try:
        with _make_client(migrated_db, monkeypatch) as client:
            monkeypatch.setenv("BINANCE_DEMO_API_KEY", "fake-demo-key")
            monkeypatch.setenv("BINANCE_DEMO_API_SECRET", "fake-demo-secret")
            get_settings.cache_clear()

            assert client.post("/api/positions/reconcile").status_code == 401
            tok = client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "aegis-recon-pass-99"},
            ).json()["access_token"]
            headers = {"Authorization": f"Bearer {tok}"}

            # Before reconcile: exchange_only surfaced on /api/positions/live AND KPI count == 1
            r_live = client.get("/api/positions/live", headers=headers)
            assert r_live.status_code == 200
            body_live = r_live.json()
            assert body_live["count"] == 1
            assert body_live["exchange_only_count"] == 1
            assert body_live["positions"][0]["source"] == "exchange_only"

            r_acc = client.get("/api/account/summary", headers=headers)
            assert r_acc.status_code == 200
            assert r_acc.json()["open_positions_count"] == 1

            # Trigger POST /api/positions/reconcile -> imports orphan into DB -> source becomes db+exchange!
            r_rec = client.post("/api/positions/reconcile", headers=headers)
            assert r_rec.status_code == 200
            rec_body = r_rec.json()
            assert rec_body["imported_from_exchange"] == ["BTCUSDT"]
            assert rec_body["stops_verified"] == ["BTCUSDT"]
            assert rec_body["open_positions_count"] == 1
            assert rec_body["positions"][0]["source"] == "db+exchange"

        # Verify reconciler NEVER marks an unprotected open exchange position closed when close_position_fn=None
        with Session(migrated_db) as s:
            rep = reconcile_positions_after_restart(
                session=s,
                market_type=MARKET_TYPE_FUTURES,
                exchange_positions=[
                    ExchangePositionSnapshot("SOL/USDT:USDT", "long", 1.0, 150.0, leverage=2)
                ],
                exchange_stop_orders=[],
                place_stop_fn=None,
                close_position_fn=None,
            )
            assert "SOLUSDT" in rep.imported_from_exchange
            assert rep.fail_closed_positions == []
            sol_row = s.scalar(
                select(Trade).where(Trade.symbol == "SOLUSDT", Trade.status == "open")
            )
            assert sol_row is not None
    finally:
        get_settings.cache_clear()
