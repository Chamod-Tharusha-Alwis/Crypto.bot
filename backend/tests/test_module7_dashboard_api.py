"""Tests for Module 7: Dashboard overview, Start/Stop, Kill Switch, leverage locks, and rollback API (with JWT auth)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import EquitySnapshot, ModelVersion, Trade
from app.db.session import get_db
from app.main import create_app
from app.safety import MARKET_TYPE_FUTURES, MARKET_TYPE_SPOT


def test_dashboard_overview_controls_leverage_and_rollback(
    migrated_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "strong-test-pass-123")
    monkeypatch.setenv("JWT_SECRET_KEY", "unit-test-jwt-secret-key-0123456789abcdef")
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("DISABLE_STARTUP_DB_SEED", "1")
    get_settings.cache_clear()

    app = create_app()

    def _override_db():
        with Session(migrated_db) as s:
            yield s

    app.dependency_overrides[get_db] = _override_db

    now = datetime.now(timezone.utc)
    f1 = tmp_path / "m1.txt"
    f2 = tmp_path / "m2.txt"
    f1.write_text("dummy_model_1", encoding="utf-8")
    f2.write_text("dummy_model_2", encoding="utf-8")

    with Session(migrated_db) as session:
        m1 = ModelVersion(
            symbol="BTCUSDT",
            market_type=MARKET_TYPE_FUTURES,
            timeframe="1h",
            version_tag="btc_fut_v1",
            artifact_path=str(f1),
            train_start=now,
            train_end=now,
            val_start=now,
            val_end=now,
            metrics_json={"total_return_pct": 0.02},
            baseline_comparison_json={"honest_assessment": "baseline check"},
            status="retired",
            promoted_at=now,
        )
        m2 = ModelVersion(
            symbol="BTCUSDT",
            market_type=MARKET_TYPE_FUTURES,
            timeframe="1h",
            version_tag="btc_fut_v2",
            artifact_path=str(f2),
            train_start=now,
            train_end=now,
            val_start=now,
            val_end=now,
            metrics_json={"total_return_pct": 0.05},
            baseline_comparison_json={"honest_assessment": "v2"},
            status="active",
            promoted_at=now,
        )
        session.add_all([m1, m2])
        session.flush()
        m1_id = m1.id

        session.add(
            Trade(
                symbol="BTCUSDT",
                broker="binance_demo_usdtm_futures",
                market_type=MARKET_TYPE_FUTURES,
                leverage=2,
                margin_mode="isolated",
                side="long",
                qty=0.1,
                entry_price=50000.0,
                exit_price=51000.0,
                stop_loss=49000.0,
                fee=5.0,
                funding_paid=1.0,
                pnl=94.0,
                pnl_pct=0.0094,
                status="closed",
                model_version_id=m2.id,
            )
        )
        session.add(
            EquitySnapshot(
                symbol="BTCUSDT",
                market_type=MARKET_TYPE_FUTURES,
                equity=10094.0,
                balance=10094.0,
                peak_equity=10200.0,
                drawdown_pct=0.010392,
            )
        )
        from datetime import timedelta
        from app.db.models import Candle

        session.add(
            Candle(
                symbol="BTCUSDT",
                market_type=MARKET_TYPE_FUTURES,
                timeframe="1h",
                open_time=now - timedelta(hours=2),
                close_time=now - timedelta(hours=1),
                open=50000.0,
                high=50200.0,
                low=49900.0,
                close=50100.0,
                volume=100.0,
                source="binance_demo_futures",
            )
        )
        session.commit()

    try:
        with TestClient(app) as client:
            # Login via JWT
            r_login = client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "strong-test-pass-123"},
            )
            assert r_login.status_code == 200
            headers = {"Authorization": f"Bearer {r_login.json()['access_token']}"}

            # 1. Overview shows DEMO ONLY, default separated bots, summary, trades, equity, models
            r = client.get("/api/dashboard/overview", headers=headers)
            assert r.status_code == 200
            body = r.json()
            assert body["mode"] == "paper_demo"
            assert body["real_money_enabled"] is False
            assert len(body["bots"]) == 5
            assert all(b["running"] is False for b in body["bots"])
            assert all(b["execution_mode"] == "signal_only" for b in body["bots"])
            assert body["summary"]["realized_pnl"] == 94.0
            assert len(body["trades"]) == 1
            assert len(body["equity_curve"]) == 1

            # 2. Start & stop bot
            assert (
                client.post("/api/bots/BTCUSDT/usdtm_futures/start", headers=headers).json()[
                    "running"
                ]
                is True
            )
            assert (
                client.post("/api/bots/BTCUSDT/usdtm_futures/stop", headers=headers).json()[
                    "running"
                ]
                is False
            )

            # 3. Leverage update: 20x allowed, 21x blocked, spot 2x blocked
            assert (
                client.post(
                    "/api/bots/BTCUSDT/usdtm_futures/leverage",
                    json={"leverage": 20},
                    headers=headers,
                ).status_code
                == 200
            )
            assert (
                client.post(
                    "/api/bots/BTCUSDT/usdtm_futures/leverage",
                    json={"leverage": 21},
                    headers=headers,
                ).status_code
                == 400
            )
            assert (
                client.post(
                    "/api/bots/BTCUSDT/spot/leverage", json={"leverage": 2}, headers=headers
                ).status_code
                == 400
            )

            # 4. Kill switch stops bot, logs alert, and blocks restart until reset
            r_ks = client.post(
                "/api/bots/BTCUSDT/usdtm_futures/kill-switch",
                json={"reason": "operator_halt"},
                headers=headers,
            )
            assert r_ks.status_code == 200
            assert r_ks.json()["kill_switch_triggered"] is True
            assert (
                client.post("/api/bots/BTCUSDT/usdtm_futures/start", headers=headers).status_code
                == 409
            )
            assert (
                client.post(
                    "/api/bots/BTCUSDT/usdtm_futures/kill-switch/reset", headers=headers
                ).status_code
                == 200
            )
            assert (
                client.post("/api/bots/BTCUSDT/usdtm_futures/start", headers=headers).status_code
                == 200
            )

            # 5. Rollback restores m1 atomically
            r_rb = client.post(
                "/api/models/BTCUSDT/usdtm_futures/rollback",
                json={"target_model_id": m1_id},
                headers=headers,
            )
            assert r_rb.status_code == 200
            assert r_rb.json()["version_tag"] == "btc_fut_v1"
            assert r_rb.json()["status"] == "active"

            # 6. Spot filter returns zero futures trades (strict separation)
            r_spot = client.get(
                f"/api/dashboard/overview?market_type={MARKET_TYPE_SPOT}", headers=headers
            )
            assert r_spot.status_code == 200
            assert len(r_spot.json()["trades"]) == 0
    finally:
        get_settings.cache_clear()
