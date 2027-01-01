"""Phase 5 tests: Profit Reports (TP/SL/Early Exit/Manual Close breakdown, filters, CSV export,
numeric consistency) and System Health 12-point Preflight (critical failure blocks new entries)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session

from app.api.auth import reset_login_rate_limiter
from app.api.reports import get_profit_report, render_profit_report_csv
from app.config import get_settings
from app.db.models import Trade
from app.db.session import get_db
from app.main import create_app
from app.runtime.preflight import (
    is_new_entries_blocked_by_preflight,
    run_system_preflight,
    set_last_preflight_report,
)
from app.safety import ACCOUNT_ENV_DEMO, MARKET_TYPE_FUTURES


def test_profit_report_breakdown_filters_and_csv_export(migrated_db, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    with Session(migrated_db) as s:
        s.add_all(
            [
                Trade(
                    account_env=ACCOUNT_ENV_DEMO,
                    symbol="BTCUSDT",
                    broker="binance_demo_usdtm_futures",
                    market_type=MARKET_TYPE_FUTURES,
                    leverage=2,
                    selected_leverage=2,
                    margin_mode="isolated",
                    side="long",
                    qty=0.01,
                    entry_price=50_000.0,
                    exit_price=51_000.0,
                    stop_loss=49_000.0,
                    fee=0.40,
                    funding_paid=0.10,
                    pnl=9.50,
                    status="closed",
                    reason="take_profit_hit",
                    opened_at=now - timedelta(days=5),
                    closed_at=now - timedelta(days=5) + timedelta(hours=3),
                ),
                Trade(
                    account_env=ACCOUNT_ENV_DEMO,
                    symbol="SOLUSDT",
                    broker="binance_demo_usdtm_futures",
                    market_type=MARKET_TYPE_FUTURES,
                    leverage=3,
                    selected_leverage=3,
                    margin_mode="isolated",
                    side="short",
                    qty=1.0,
                    entry_price=150.0,
                    exit_price=154.0,
                    stop_loss=154.0,
                    fee=0.15,
                    funding_paid=0.05,
                    pnl=-4.20,
                    status="closed",
                    reason="stop_loss_hit",
                    opened_at=now - timedelta(days=3),
                    closed_at=now - timedelta(days=3) + timedelta(hours=1),
                ),
                Trade(
                    account_env=ACCOUNT_ENV_DEMO,
                    symbol="ETHUSDT",
                    broker="binance_demo_usdtm_futures",
                    market_type=MARKET_TYPE_FUTURES,
                    leverage=2,
                    selected_leverage=2,
                    margin_mode="isolated",
                    side="long",
                    qty=0.1,
                    entry_price=3000.0,
                    exit_price=3020.0,
                    stop_loss=2900.0,
                    fee=0.20,
                    funding_paid=0.0,
                    pnl=1.80,
                    status="closed",
                    reason="early_exit_opposite_signal",
                    opened_at=now - timedelta(days=2),
                    closed_at=now - timedelta(days=2) + timedelta(hours=2),
                ),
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
                    entry_price=50_000.0,
                    exit_price=49_600.0,
                    stop_loss=49_000.0,
                    fee=0.0,
                    funding_paid=0.0,
                    pnl=-1.20,
                    status="closed",
                    reason="manual_dashboard_emergency_close",
                    opened_at=now - timedelta(days=1),
                    closed_at=now - timedelta(days=1) + timedelta(minutes=20),
                ),
            ]
        )
        s.commit()

        rep = get_profit_report(s, range_key="30d", account_env=ACCOUNT_ENV_DEMO, now_utc=now)
        assert rep["summary"]["closed_trades"] == 4
        assert rep["summary"]["net_profit_usdt"] == pytest.approx(5.90)
        assert rep["summary"]["total_fees_usdt"] == pytest.approx(0.75)
        assert rep["summary"]["total_funding_usdt"] == pytest.approx(0.15)
        assert rep["summary"]["win_rate"] == pytest.approx(0.50)
        assert rep["breakdown"]["take_profit_hits"] == {"count": 1, "total_gained_usdt": 9.5}
        assert rep["breakdown"]["stop_loss_hits"] == {"count": 1, "total_lost_usdt": -4.2}
        assert rep["breakdown"]["early_exits"] == {"count": 1, "net_pnl_usdt": 1.8}
        assert rep["breakdown"]["manual_closes"] == {"count": 1, "net_pnl_usdt": -1.2}
        assert len(rep["equity_curve"]) == 4

        # Filter by coin & direction
        rep_short = get_profit_report(s, range_key="30d", direction="short", now_utc=now)
        assert rep_short["summary"]["closed_trades"] == 1
        assert rep_short["summary"]["net_profit_usdt"] == pytest.approx(-4.20)

        csv_txt = render_profit_report_csv(rep)
        assert "exit_bucket" in csv_txt
        assert "take_profit_hit" in csv_txt
        assert "early_exit_opposite_signal" in csv_txt

    # Verify authenticated endpoints
    reset_login_rate_limiter()
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "p5-report-pass-123")
    monkeypatch.setenv("JWT_SECRET_KEY", "p5-jwt-secret-0123456789abcdef012345")
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("DISABLE_STARTUP_DB_SEED", "1")
    monkeypatch.setenv("DISABLE_STARTUP_RECONCILE", "1")
    get_settings.cache_clear()
    app = create_app()

    def _override_db():
        with Session(migrated_db) as sess:
            yield sess

    app.dependency_overrides[get_db] = _override_db
    try:
        with TestClient(app) as client:
            tok = client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "p5-report-pass-123"},
            ).json()["access_token"]
            headers = {"Authorization": f"Bearer {tok}"}

            r_json = client.get("/api/reports/profit?range=all", headers=headers)
            assert r_json.status_code == 200
            assert r_json.json()["summary"]["closed_trades"] == 4

            r_csv = client.get("/api/reports/profit/csv?range=all", headers=headers)
            assert r_csv.status_code == 200
            assert "text/csv" in r_csv.headers.get("content-type", "")
    finally:
        reset_login_rate_limiter()
        get_settings.cache_clear()


def test_preflight_checks_all_12_items_and_critical_failure_blocks_new_entries(migrated_db) -> None:
    try:
        with Session(migrated_db) as s:
            rep = run_system_preflight(s, skip_external_network=True)
            ids = {c["id"] for c in rep["checks"]}
            expected = {
                "database",
                "migrations",
                "exchange_api",
                "clock_drift",
                "websocket",
                "scheduler",
                "data_freshness",
                "model_validity",
                "disk",
                "memory",
                "news_feeds",
                "email",
                "stop_loss_protection",
            }
            assert expected.issubset(ids)
            assert rep["open_positions_still_managed"] is True
            assert rep["new_entries_blocked"] is False

            # Simulate a critical failure (e.g. severe clock drift > 4000ms) -> blocks new entries!
            set_last_preflight_report(
                {
                    **rep,
                    "overall_status": "Failed",
                    "new_entries_blocked": True,
                    "checks": [
                        {
                            "id": "clock_drift",
                            "name": "Server Clock Drift",
                            "status": "Failed",
                            "critical": True,
                            "detail": "Severe clock drift 7500 ms",
                            "fix": "Sync NTP",
                        }
                    ],
                }
            )
            blocked, reasons = is_new_entries_blocked_by_preflight()
            assert blocked is True
            assert any("Clock Drift" in r for r in reasons)
    finally:
        set_last_preflight_report(None)
