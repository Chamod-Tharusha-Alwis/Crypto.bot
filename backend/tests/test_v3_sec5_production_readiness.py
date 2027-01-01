"""Master Prompt v3 — Section 5: Production Readiness Tests.

Covers:
1. Authenticated password change revokes all prior JWTs via token_version & rejects wrong password.
2. Exchange timeout / unreachable errors degrade cleanly without 500 or secret leakage.
3. Duplicate order idempotency: same client_order_id never creates duplicate DB trades.
4. Partial fill handling: exchange SL is sized to ACTUAL filled qty (never larger requested qty).
5. Clock drift > threshold turns System Health preflight FAILED and blocks new entries.
6. Scheduler job failure dispatches CRITICAL scheduler_job_failed alert.
7. Daily loss limit breach triggers kill switch and dispatches CRITICAL daily_loss_limit alert.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.auth import reset_login_rate_limiter
from app.api.live_market import fetch_live_account_summary
from app.config import get_settings
from app.db.models import Alert, BotState, Trade
from app.execution.binance_demo import BinanceDemoExecutor
from app.main import create_app
from app.retraining.scheduler import run_daily_retraining_job
from app.risk.engine import AccountState, MarketSnapshot, OrderIntent, RiskDecision, RiskEngine
from app.runtime.preflight import run_system_preflight
from app.safety import ACCOUNT_ENV_DEMO, MARKET_TYPE_FUTURES


def test_sec5_password_change_revokes_old_tokens_and_rejects_bad_password(migrated_db):
    reset_login_rate_limiter()
    client = TestClient(create_app())
    s = get_settings()

    r_login = client.post("/api/auth/login", json={"username": s.admin_username, "password": s.admin_password})
    assert r_login.status_code == 200
    old_token = r_login.json()["access_token"]
    old_hdr = {"Authorization": f"Bearer {old_token}"}

    # Wrong current password rejected with 401
    r_bad = client.post(
        "/api/auth/change-password",
        headers=old_hdr,
        json={"current_password": "wrong_password_123", "new_password": "NewStrongPassword#2027"},
    )
    assert r_bad.status_code == 401

    # Valid password change succeeds and returns fresh token
    r_ok = client.post(
        "/api/auth/change-password",
        headers=old_hdr,
        json={"current_password": s.admin_password, "new_password": "NewStrongPassword#2027"},
    )
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["previous_sessions_revoked"] is True
    new_token = body["access_token"]
    assert new_token != old_token

    # Old token is IMMEDIATELY revoked (401)!
    assert client.get("/api/auth/me", headers=old_hdr).status_code == 401
    # New token works!
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {new_token}"}).status_code == 200


def test_sec5_exchange_timeout_degrades_cleanly_without_secret_leak(migrated_db):
    class _TimeoutExchange:
        def fetch_balance(self, params=None):
            raise TimeoutError("Read timed out connecting to demo-fapi.binance.com apiKey=SECRET_SHOULD_REDACT")

        def fetch_positions(self):
            raise TimeoutError("Read timed out")

    with Session(migrated_db) as session:
        summary = fetch_live_account_summary(session, futures_exchange=_TimeoutExchange())
        assert summary["degraded"] is True
        assert summary["degraded_reason"]
        assert "SECRET_SHOULD_REDACT" not in summary["degraded_reason"]


def test_sec5_partial_fill_sizes_stop_loss_to_actual_filled_qty_and_idempotency(migrated_db):
    """Partial fill (filled=0.004 out of requested=0.010) must size SL to 0.004,
    and replaying the same client_order_id must be idempotent (no duplicate order)."""
    placed_orders: list[dict] = []

    class _PartialFillExchange:
        id = "binanceusdm"
        urls = {
            "api": {
                "fapiPublic": "https://demo-fapi.binance.com/fapi/v1",
                "fapiPrivate": "https://demo-fapi.binance.com/fapi/v1",
            }
        }
        markets = {
            "BTC/USDT:USDT": {
                "symbol": "BTC/USDT:USDT",
                "limits": {"amount": {"min": 0.001}, "cost": {"min": 5.0}},
                "precision": {"amount": 0.001, "price": 0.1},
                "info": {
                    "filters": [
                        {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                        {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                        {"filterType": "MIN_NOTIONAL", "notional": "5"},
                    ]
                },
            }
        }

        def load_markets(self):
            return self.markets

        def set_position_mode(self, hedged, sym):
            return {"msg": "ok"}

        def set_margin_mode(self, mode, sym):
            return {"msg": "ok"}

        def set_leverage(self, lev, sym):
            return {"leverage": lev}

        def create_order(self, symbol, type, side, amount, price=None, params=None):
            rec = {"symbol": symbol, "type": type, "side": side, "amount": amount, "params": params or {}}
            placed_orders.append(rec)
            if type == "market":
                # Simulate PARTIAL FILL: only 0.004 filled out of 0.010 requested!
                return {
                    "id": "entry_partial_1",
                    "average": 50000.0,
                    "filled": 0.004,
                    "status": "closed",
                    "fee": {"cost": 0.10},
                }
            return {"id": f"sl_order_{len(placed_orders)}", "status": "open"}

    with Session(migrated_db) as session:
        ex = _PartialFillExchange()
        executor = BinanceDemoExecutor(exchange=ex, market_type=MARKET_TYPE_FUTURES)
        decision = RiskDecision(
            approved=True,
            reason="approved_test_partial",
            symbol="BTCUSDT",
            market_type=MARKET_TYPE_FUTURES,
            side="long",
            qty=0.010,
            entry_price=50000.0,
            stop_loss=49000.0,
            take_profit=52000.0,
            liquidation_price=25500.0,
            leverage=2,
            selected_leverage=2,
            margin_mode="isolated",
            risk_pct=0.01,
            risk_amount=10.0,
            strategy_name="test_partial",
            strategy_version="1.0",
            timeframe="1h",
            entry_reason="partial_fill_test",
        )
        t1 = executor.execute(
            session, decision, client_order_id="idem_key_sec5_001"
        )
        assert abs(t1.qty - 0.004) < 1e-9
        # Verify SL order was placed with ACTUAL filled qty (0.004), NOT requested 0.010!
        sl_orders = [o for o in placed_orders if o["type"] != "market"]
        assert len(sl_orders) >= 1
        assert abs(float(sl_orders[0]["amount"]) - 0.004) < 1e-9

        # Replay with identical client_order_id -> MUST return existing trade without placing new exchange order!
        orders_before = len(placed_orders)
        t2 = executor.execute(
            session, decision, client_order_id="idem_key_sec5_001"
        )
        assert t2.id == t1.id
        assert len(placed_orders) == orders_before


def test_sec5_clock_drift_fails_preflight_and_blocks_entries(migrated_db):
    now = datetime.now(timezone.utc)
    drifted_ms = int(now.timestamp() * 1000) - 12_500

    def _handler(request: httpx.Request) -> httpx.Response:
        if "time" in str(request.url):
            return httpx.Response(200, json={"serverTime": drifted_ms})
        return httpx.Response(200, json={})

    with Session(migrated_db) as session:
        with httpx.Client(transport=httpx.MockTransport(_handler)) as mock_client:
            pf = run_system_preflight(session, http_client=mock_client, now_utc=now)
            drift_chk = next(c for c in pf["checks"] if c["id"] == "clock_drift")
            assert drift_chk["status"] == "Failed"
            assert pf["new_entries_blocked"] is True
            assert pf["overall_status"] == "Failed"


def test_sec5_scheduler_failure_and_daily_loss_limit_dispatch_alerts(migrated_db):
    # 1. Scheduler crash dispatches CRITICAL scheduler_job_failed alert
    with patch("app.retraining.scheduler.train_and_evaluate_all_bots", side_effect=RuntimeError("boom_retrain")):
        res = run_daily_retraining_job()
        assert res["status"] == "error"

    with Session(migrated_db) as session:
        alerts = list(
            session.scalars(
                select(Alert).where(Alert.category == "scheduler_job_failed")
            ).all()
        )
        assert len(alerts) >= 1
        assert alerts[-1].severity == "CRITICAL"

        # 2. Daily loss limit triggers kill switch and dispatches CRITICAL daily_loss_limit alert
        engine = RiskEngine()
        bot = BotState(
            symbol="BTCUSDT",
            market_type=MARKET_TYPE_FUTURES,
            leverage=2,
            margin_mode="isolated",
            position_mode="one_way",
            running=True,
            execution_mode="experimental_demo_auto",
            day_start_equity=1000.0,
        )
        session.add(bot)
        session.commit()

        dec = engine.evaluate(
            session=session,
            intent=OrderIntent(symbol="BTCUSDT", market_type=MARKET_TYPE_FUTURES, side="long", confidence=0.70),
            account=AccountState(equity=960.0, balance=960.0, day_start_equity=1000.0),
            market=MarketSnapshot(price=50000.0, atr_14=500.0),
        )
        assert dec.approved is False
        assert dec.kill_switch_tripped is True
        session.refresh(bot)
        assert bot.kill_switch_triggered is True
        dl_alerts = list(
            session.scalars(
                select(Alert).where(Alert.category == "daily_loss_limit")
            ).all()
        )
        assert len(dl_alerts) >= 1
