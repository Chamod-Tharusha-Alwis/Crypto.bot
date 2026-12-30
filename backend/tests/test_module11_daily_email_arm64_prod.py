"""Tests for daily 20:00 Asia/Colombo Resend email report (including 0-trade days),
instant kill-switch alerts, and production ARM64 Docker Compose security invariants."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
import yaml

from app.config import get_settings
from app.db.models import (
    Alert,
    BotState,
    EquitySnapshot,
    MarketSafetyDecision,
    ModelVersion,
    SystemLog,
    Trade,
)
from app.db.session import get_db
from app.main import create_app
from app.observability.alerts import RESEND_EMAILS_URL
from app.observability.daily_report import send_daily_summary_email
from app.retraining.scheduler import create_weekly_scheduler
from app.risk.engine import AccountState, MarketSnapshot, OrderIntent, RiskEngine
from app.safety import MARKET_TYPE_FUTURES


def test_scheduler_registers_2000_asia_colombo_daily_email() -> None:
    sched = create_weekly_scheduler(job_func=lambda: None, daily_email_func=lambda: None)
    daily_job = sched.get_job("daily_summary_email_colombo")
    assert daily_job is not None
    trig = daily_job.trigger
    assert str(trig.timezone) == "Asia/Colombo"
    trig_str = str(trig)
    assert "hour='20'" in trig_str and "minute='0'" in trig_str


def test_daily_email_sends_even_with_zero_trades(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_key = "re_daily_zero_secret_98765"
    monkeypatch.setenv("RESEND_API_KEY", fake_key)
    monkeypatch.setenv("ALERT_EMAIL_TO", "chamodtharusha13@gmail.com")
    get_settings.cache_clear()

    sent: list[dict[str, Any]] = []

    def _mock_resend(request: httpx.Request) -> httpx.Response:
        sent.append(
            {
                "url": str(request.url),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        return httpx.Response(200, json={"id": "daily_zero_1"})

    try:
        with Session(migrated_db) as session:
            with httpx.Client(transport=httpx.MockTransport(_mock_resend)) as mock_http:
                res = send_daily_summary_email(
                    session,
                    now_utc=datetime(2026, 12, 30, 14, 30, tzinfo=timezone.utc),  # 20:00 Asia/Colombo
                    http_client=mock_http,
                )
            assert res["delivered"] is True
            assert len(sent) == 1
            assert sent[0]["url"] == RESEND_EMAILS_URL
            assert sent[0]["body"]["to"] == ["chamodtharusha13@gmail.com"]
            body_text = sent[0]["body"]["text"]
            assert "DEMO / PAPER ONLY" in body_text
            assert "No trades executed in the last 24 hours" in body_text
            assert "None (0 trades)" in body_text
            assert "2026-12-30 20:00:00" in body_text
            assert fake_key not in body_text
    finally:
        get_settings.cache_clear()


def test_daily_email_includes_all_required_metrics_and_api_endpoint(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_key = "re_daily_full_secret_54321"
    monkeypatch.setenv("RESEND_API_KEY", fake_key)
    monkeypatch.setenv("ALERT_EMAIL_TO", "chamodtharusha13@gmail.com")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "daily-admin-pass-123")
    monkeypatch.setenv("JWT_SECRET_KEY", "daily-jwt-secret-key-0123456789abcdef0123")
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("DISABLE_STARTUP_DB_SEED", "1")
    get_settings.cache_clear()

    now = datetime(2026, 12, 30, 14, 30, tzinfo=timezone.utc)
    sent_bodies: list[str] = []

    def _mock_resend(request: httpx.Request) -> httpx.Response:
        sent_bodies.append(json.loads(request.content.decode("utf-8"))["text"])
        return httpx.Response(200, json={"id": "daily_full_1"})

    try:
        with Session(migrated_db) as session:
            mv = ModelVersion(
                symbol="BTCUSDT",
                market_type=MARKET_TYPE_FUTURES,
                timeframe="1h",
                version_tag="btc_fut_v7_prod_demo",
                artifact_path="/app/artifacts/models/btc_v7.txt",
                train_start=now,
                train_end=now,
                val_start=now,
                val_end=now,
                metrics_json={"total_return_pct": 0.03},
                baseline_comparison_json={},
                status="active",
                approved_for_auto=False,
            )
            session.add(mv)
            session.flush()

            session.add(
                BotState(
                    symbol="BTCUSDT",
                    market_type=MARKET_TYPE_FUTURES,
                    leverage=2,
                    margin_mode="isolated",
                    position_mode="one_way",
                    execution_mode="signal_only",
                    running=False,
                    active_model_id=mv.id,
                )
            )
            # Closed trade + Open position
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
                    exit_price=51200.0,
                    stop_loss=49000.0,
                    fee=10.12,
                    funding_paid=0.50,
                    pnl=109.38,
                    status="closed",
                    reason="take_profit",
                    opened_at=now,
                    closed_at=now,
                )
            )
            session.add(
                Trade(
                    symbol="ETHUSDT",
                    broker="binance_demo_usdtm_futures",
                    market_type=MARKET_TYPE_FUTURES,
                    leverage=2,
                    margin_mode="isolated",
                    side="short",
                    qty=1.5,
                    entry_price=3000.0,
                    stop_loss=3100.0,
                    take_profit=2800.0,
                    stop_order_id="demo-sl-eth-1",
                    status="open",
                    reason="risk_approved_demo_entry",
                    opened_at=now,
                )
            )
            session.add(
                EquitySnapshot(
                    symbol="BTCUSDT",
                    market_type=MARKET_TYPE_FUTURES,
                    timestamp=now,
                    equity=10109.38,
                    balance=10109.38,
                    peak_equity=10300.0,
                    drawdown_pct=0.0185,
                )
            )
            session.add(
                MarketSafetyDecision(
                    symbol="BTCUSDT",
                    decision="PAUSE",
                    size_multiplier=0.0,
                    reasons_json=["Macro blackout (FOMC Policy Decision)"],
                    active_stop_losses_preserved=True,
                    evaluated_at=now,
                )
            )
            session.add(
                SystemLog(
                    level="ERROR",
                    module="collector",
                    message="Transient timeout fetching RSS feed",
                    created_at=now,
                )
            )
            session.commit()

            with httpx.Client(transport=httpx.MockTransport(_mock_resend)) as mock_http:
                res = send_daily_summary_email(session, now_utc=now, http_client=mock_http)

            assert res["delivered"] is True
            txt = sent_bodies[0]
            # Verify ALL required fields appear in the daily email body
            assert "$109.38" in txt  # PnL after fees
            assert "BTCUSDT" in txt and "ETHUSDT" in txt  # coins traded & open positions
            assert "entry=50000.0000" in txt and "exit=51200.0000" in txt
            assert "demo-sl-eth-1" in txt  # open position + stop order
            assert "100.0%" in txt  # win rate
            assert "$10109.38" in txt  # balance/equity
            assert "1.85%" in txt  # drawdown
            assert "Macro blackout (FOMC Policy Decision)" in txt  # pause reason
            assert "Transient timeout fetching RSS feed" in txt  # errors
            assert "btc_fut_v7_prod_demo" in txt  # model version
            assert fake_key not in txt

        # Verify POST /api/reports/daily/send works (with unconfigured key -> safe no-crash)
        monkeypatch.setenv("RESEND_API_KEY", "")
        get_settings.cache_clear()
        app = create_app()

        def _override_db():
            with Session(migrated_db) as s:
                yield s

        app.dependency_overrides[get_db] = _override_db
        with TestClient(app) as client:
            tok = client.post(
                "/api/auth/login", json={"username": "admin", "password": "daily-admin-pass-123"}
            ).json()["access_token"]
            r = client.post("/api/reports/daily/send", headers={"Authorization": f"Bearer {tok}"})
            assert r.status_code == 200
            assert r.json()["recipient"] == "chamodtharusha13@gmail.com"
    finally:
        get_settings.cache_clear()


def test_daily_loss_kill_switch_emits_instant_critical_alert(migrated_db) -> None:
    with Session(migrated_db) as session:
        dec = RiskEngine().evaluate(
            session=session,
            intent=OrderIntent("BTCUSDT", MARKET_TYPE_FUTURES, "long", 0.8),
            account=AccountState(equity=9_650.0, balance=9_650.0, day_start_equity=10_000.0),
            market=MarketSnapshot(price=50_000.0, atr_14=500.0),
        )
        assert dec.approved is False
        assert dec.kill_switch_tripped is True

        alerts = session.scalars(select(Alert).where(Alert.category == "kill_switch")).all()
        assert len(alerts) >= 1
        assert alerts[0].severity == "CRITICAL"
        assert "KILL SWITCH TRIGGERED" in alerts[0].message


def test_prod_compose_exposes_only_80_443_and_restart_unless_stopped() -> None:
    # Verify docker-compose.prod.yml if accessible from repo root (mounted/host runs)
    repo_root = Path(__file__).resolve().parents[2]
    prod_compose = repo_root / "docker-compose.prod.yml"
    if not prod_compose.exists():
        return  # inside backend-only container image rootDir is /app

    spec = yaml.safe_load(prod_compose.read_text(encoding="utf-8"))
    services = spec["services"]
    for name, svc in services.items():
        assert svc.get("restart") == "unless-stopped", f"{name} missing restart: unless-stopped"
        ports = svc.get("ports", [])
        if name == "caddy":
            assert any("80:80" in str(p) for p in ports)
            assert any("443:443" in str(p) for p in ports)
        else:
            assert not ports, f"Private service {name} must NOT expose host ports: {ports}"
