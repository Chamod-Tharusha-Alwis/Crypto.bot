"""Phase 6 tests: Per-strategy net PnL after costs, unproven experimental fallback labeling,
pending accounting display (never $0.00), overview API contract, and walk-forward OOS gate integrity."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.reports import get_profit_report
from app.config import get_settings
from app.db.models import Trade
from app.main import create_app
from app.safety import ACCOUNT_ENV_DEMO, MARKET_TYPE_FUTURES
from app.scanner.all_coin import is_model_valid_for_active


def _auth_headers(client: TestClient, password: str = "phase6-test-pass-123") -> dict[str, str]:
    resp = client.post("/api/auth/login", json={"username": "admin", "password": password})
    assert resp.status_code == 200
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def test_phase6_profit_report_separates_net_pnl_by_strategy_and_flags_unproven(migrated_db) -> None:
    now = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)
    with Session(migrated_db) as session:
        trades = [
            Trade(
                account_env=ACCOUNT_ENV_DEMO,
                symbol="BTCUSDT",
                market_type=MARKET_TYPE_FUTURES,
                broker="binance_demo_usdtm_futures",
                leverage=2,
                selected_leverage=2,
                margin_mode="isolated",
                side="long",
                qty=0.01,
                entry_price=50000.0,
                exit_price=51000.0,
                stop_loss=49000.0,
                take_profit=51000.0,
                fee=0.40,
                funding_paid=0.10,
                pnl=9.50,
                status="closed",
                accounting_status="reconciled",
                reason="take_profit_filled_via_algo_stream",
                strategy_name="ema_crossover",
                strategy_version="1.0",
                timeframe="1h",
                opened_at=now - timedelta(hours=5),
                closed_at=now - timedelta(hours=4),
            ),
            Trade(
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
                exit_price=0.0002847,
                stop_loss=0.0002680,
                take_profit=0.0002847,
                fee=0.04,
                funding_paid=0.01,
                pnl=1.6769,
                status="closed",
                accounting_status="reconciled",
                reason="take_profit_filled_via_algo_stream",
                strategy_name="mtf_experimental_fallback",
                strategy_version="fallback",
                timeframe="30m",
                opened_at=now - timedelta(hours=3),
                closed_at=now - timedelta(hours=2),
            ),
            Trade(
                account_env=ACCOUNT_ENV_DEMO,
                symbol="ETHUSDT",
                market_type=MARKET_TYPE_FUTURES,
                broker="binance_demo_usdtm_futures",
                leverage=2,
                selected_leverage=2,
                margin_mode="isolated",
                side="short",
                qty=0.1,
                entry_price=3000.0,
                exit_price=None,
                stop_loss=3060.0,
                take_profit=2900.0,
                fee=0.0,
                funding_paid=0.0,
                pnl=None,
                status="closed",
                accounting_status="pending",
                reason="reconciled_closed_during_downtime",
                strategy_name="mtf_experimental_fallback",
                opened_at=now - timedelta(hours=2),
                closed_at=now - timedelta(hours=1),
            ),
        ]
        session.add_all(trades)
        session.commit()

        rep = get_profit_report(session, range_key="7d", now_utc=now)
        assert rep["summary"]["closed_trades"] == 3
        assert rep["summary"]["pending_trades"] == 1
        assert abs(rep["summary"]["net_profit_usdt"] - (9.50 + 1.6769)) < 1e-4

        by_strat = {r["strategy_name"]: r for r in rep["by_strategy"]}
        assert set(by_strat.keys()) == {"ema_crossover", "mtf_experimental_fallback"}
        assert by_strat["ema_crossover"]["unproven"] is False
        assert by_strat["ema_crossover"]["trades"] == 1
        assert abs(by_strat["ema_crossover"]["net_pnl_usdt"] - 9.50) < 1e-4
        assert by_strat["mtf_experimental_fallback"]["unproven"] is True
        assert by_strat["mtf_experimental_fallback"]["trades"] == 1  # pending row not faked as $0.00!
        assert abs(by_strat["mtf_experimental_fallback"]["net_pnl_usdt"] - 1.6769) < 1e-4

        pending_row = next(r for r in rep["trades"] if r["symbol"] == "ETHUSDT")
        assert pending_row["accounting_status"] == "pending"
        assert pending_row["exit_price"] is None
        assert pending_row["pnl"] is None
        assert pending_row["unproven"] is True


def test_phase6_overview_and_profit_report_http_endpoints_and_oos_gate(migrated_db, monkeypatch) -> None:
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "phase6-test-pass-123")
    monkeypatch.setenv("JWT_SECRET_KEY", "phase6-jwt-secret-key-0123456789abcdef0123")
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("DISABLE_STARTUP_DB_SEED", "1")
    monkeypatch.setenv("DISABLE_STARTUP_RECONCILE", "1")
    get_settings.cache_clear()
    app = create_app()
    now = datetime.now(timezone.utc)
    with Session(migrated_db) as session:
        session.add(
            Trade(
                account_env=ACCOUNT_ENV_DEMO,
                symbol="SOLUSDT",
                market_type=MARKET_TYPE_FUTURES,
                broker="binance_demo_usdtm_futures",
                leverage=2,
                selected_leverage=2,
                margin_mode="isolated",
                side="long",
                qty=1.0,
                entry_price=150.0,
                exit_price=None,
                stop_loss=145.0,
                take_profit=160.0,
                tp_order_id="algo-tp-1",
                pnl=None,
                status="closed",
                accounting_status="pending",
                reason="reconciled_closed_during_downtime",
                strategy_name="mtf_experimental_fallback",
                opened_at=now - timedelta(hours=2),
                closed_at=now - timedelta(hours=1),
            )
        )
        session.commit()

    with TestClient(app) as client:
        headers = _auth_headers(client)
        ov = client.get("/api/dashboard/overview", headers=headers)
        assert ov.status_code == 200
        trades = ov.json()["trades"]
        sol = next(t for t in trades if t["symbol"] == "SOLUSDT")
        assert sol["accounting_status"] == "pending"
        assert sol["exit_price"] is None
        assert sol["pnl"] is None
        assert sol["unproven"] is True
        assert sol["tp_order_id"] == "algo-tp-1"

        pr = client.get("/api/reports/profit?range=7d", headers=headers)
        assert pr.status_code == 200
        pr_body = pr.json()
        assert pr_body["summary"]["pending_trades"] >= 1
        assert isinstance(pr_body["by_strategy"], list)

    # Verify walk-forward OOS model gate remains strictly enforced (negative return rejected)
    ok_neg, reasons_neg = is_model_valid_for_active(
        {"total_return_pct": -0.02, "sharpe": 0.4, "num_trades": 50},
        expected_timeframe="30m",
        model_timeframe="30m",
    )
    assert ok_neg is False
    assert any("negative" in r.lower() or "return" in r.lower() for r in reasons_neg)
