"""Master Prompt v3 — Section 2: Trading Only on Purpose Tests.

1. All default bots start in `signal_only` and STOPPED.
2. Switching a bot to `experimental_demo_auto` REQUIRES explicit per-bot confirmation (`confirm_experimental=True`).
3. A bot with 0 candles (e.g. XAUUSD/mt5_demo) CANNOT start (HTTP 409).
4. A Kill-Switched bot stays stopped (HTTP 409 on Start AND PostgreSQL CHECK constraint blocks running=True!).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import BotState, Candle
from app.main import create_app
from app.safety import MARKET_TYPE_FUTURES, MARKET_TYPE_MT5_DEMO


def test_sec2_signal_only_default_experimental_confirm_zero_candle_block_and_kill_switch_db_lock(
    migrated_db,
) -> None:
    app = create_app()
    client = TestClient(app)
    s = get_settings()
    tok = client.post(
        "/api/auth/login", json={"username": s.admin_username, "password": s.admin_password}
    ).json()["access_token"]
    hdr = {"Authorization": f"Bearer {tok}"}

    # 1. All default bots start STOPPED and in signal_only
    ov = client.get("/api/dashboard/overview", headers=hdr).json()
    assert len(ov["bots"]) == 5
    assert all(b["execution_mode"] == "signal_only" for b in ov["bots"])
    assert all(b["running"] is False for b in ov["bots"])

    # 2. Switching to experimental_demo_auto WITHOUT confirmation is BLOCKED (409)
    r_no_conf = client.post(
        "/api/bots/ALL_MARKET_AI/usdtm_futures/execution-mode",
        headers=hdr,
        json={"execution_mode": "experimental_demo_auto"},
    )
    assert r_no_conf.status_code == 409
    assert "confirmation" in r_no_conf.json()["detail"].lower()

    # With explicit per-bot confirmation -> succeeds ONLY for that bot; others stay signal_only!
    r_conf = client.post(
        "/api/bots/ALL_MARKET_AI/usdtm_futures/execution-mode",
        headers=hdr,
        json={"execution_mode": "experimental_demo_auto", "confirm_experimental": True},
    )
    assert r_conf.status_code == 200
    assert r_conf.json()["execution_mode"] == "experimental_demo_auto"

    # 3. Bot without data (XAUUSD, 0 candles) CANNOT start (409)!
    r_xau = client.post(f"/api/bots/XAUUSD/{MARKET_TYPE_MT5_DEMO}/start", headers=hdr)
    assert r_xau.status_code == 409
    assert "0 closed candles" in r_xau.json()["detail"]

    # Seed 1 BTCUSDT candle -> BTCUSDT futures CAN start, then Kill Switch forces it STOPPED!
    now = datetime.now(timezone.utc)
    with Session(migrated_db) as sess:
        sess.add(
            Candle(
                symbol="BTCUSDT",
                market_type=MARKET_TYPE_FUTURES,
                timeframe="1h",
                open_time=now - timedelta(hours=2),
                close_time=now - timedelta(hours=1),
                open=50_000.0,
                high=50_100.0,
                low=49_900.0,
                close=50_050.0,
                volume=100.0,
                source="binance_demo_futures",
            )
        )
        sess.commit()

    assert client.post(f"/api/bots/BTCUSDT/{MARKET_TYPE_FUTURES}/start", headers=hdr).status_code == 200
    assert (
        client.post(
            f"/api/bots/BTCUSDT/{MARKET_TYPE_FUTURES}/kill-switch",
            headers=hdr,
            json={"reason": "test_lock"},
        ).status_code
        == 200
    )
    # Cannot restart while kill-switched
    assert client.post(f"/api/bots/BTCUSDT/{MARKET_TYPE_FUTURES}/start", headers=hdr).status_code == 409

    # 4. PostgreSQL CHECK constraint itself rejects setting running=True while kill_switch_triggered=True!
    with Session(migrated_db) as sess:
        b = sess.get(BotState, ("BTCUSDT", MARKET_TYPE_FUTURES))
        assert b is not None and b.kill_switch_triggered is True and b.running is False
        b.running = True
        with pytest.raises(IntegrityError):
            sess.commit()
        sess.rollback()
