"""Phases 4 & 5 tests: Security locks (demo-only WS, headers, withdrawal-key rejection) and
Operations preflight checks #14 (order_sync_stream) & #15 (pnl_reconciliation $0.05)."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.db.models import Trade
from app.main import create_app
from app.runtime.accounting import set_last_pnl_reconciliation_report
from app.runtime.preflight import run_system_preflight
from app.runtime.user_stream import _update_stream_status, reset_user_stream_status
from app.safety import ACCOUNT_ENV_DEMO, MARKET_TYPE_FUTURES


def test_phase5_preflight_warns_on_sync_stream_failure_and_pnl_mismatch(migrated_db) -> None:
    now = datetime.now(timezone.utc)
    reset_user_stream_status()
    set_last_pnl_reconciliation_report(None)

    with Session(migrated_db) as session:
        # 1. Simulate 3 consecutive User Data Stream failures + $0.25 PnL mismatch + 1 pending closed trade
        _update_stream_status(
            enabled=True,
            running=True,
            connected=False,
            consecutive_failures=3,
            last_error="WebSocket connection timed out",
        )
        set_last_pnl_reconciliation_report(
            {
                "exchange_income_available": True,
                "reconciled": False,
                "net_pnl_diff_usdt": 0.25,
                "db_pending_count": 1,
            }
        )
        session.add(
            Trade(
                account_env=ACCOUNT_ENV_DEMO,
                symbol="1000CHEEMSUSDT",
                market_type=MARKET_TYPE_FUTURES,
                broker="binance_demo_usdtm_futures",
                leverage=2,
                margin_mode="isolated",
                side="long",
                qty=1000.0,
                entry_price=0.001,
                exit_price=None,
                stop_loss=0.0009,
                pnl=None,
                status="closed",
                accounting_status="pending",
                reason="reconciled_closed_during_downtime",
                opened_at=now,
                closed_at=now,
            )
        )
        session.commit()

        pf = run_system_preflight(session, skip_external_network=True, now_utc=now)
        by_id = {c["id"]: c for c in pf["checks"]}
        assert len(pf["checks"]) == 16
        assert "credentials_encryption" in by_id
        assert by_id["order_sync_stream"]["status"] == "Warning"
        assert "3 disconnects" in by_id["order_sync_stream"]["detail"]
        assert by_id["pnl_reconciliation"]["status"] == "Warning"
        assert "0.25" in by_id["pnl_reconciliation"]["detail"]


def test_phase4_security_headers_and_health_lock(migrated_db) -> None:
    client = TestClient(create_app())
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["mode"] == "paper_demo"
    assert body["real_money_enabled"] is False
    assert r.headers.get("x-content-type-options") == "nosniff"
    assert r.headers.get("x-frame-options") == "DENY"
    assert "content-security-policy" in {k.lower() for k in r.headers.keys()}
