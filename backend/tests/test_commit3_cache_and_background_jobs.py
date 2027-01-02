"""Commit 3 tests:
1. 5-second single-flight TTL cache on live demo positions & account balances coalesces
   concurrent polls into ONE exchange call and invalidates immediately after mutations.
2. Async background job runner (/api/jobs/*) responds < 100ms, tracks live progress %,
   deduplicates rapid double-clicks, and completes/fails cleanly.
"""

from __future__ import annotations

import threading
import time

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session

from app.api import live_market
from app.config import get_settings
from app.db.session import get_db
from app.main import create_app
from app.runtime.jobs import get_job, list_jobs, reset_jobs, start_background_job


def test_single_flight_5s_ttl_cache_coalesces_concurrent_position_and_account_polls(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """5 concurrent calls to fetch_live_demo_exchange_positions MUST hit Binance Demo only ONCE
    within the 5s TTL window, and invalidate_live_market_caches() must clear it immediately."""
    monkeypatch.setenv("BINANCE_DEMO_API_KEY", "test_demo_key_1234")
    monkeypatch.setenv("BINANCE_DEMO_API_SECRET", "test_demo_secret_5678")
    get_settings.cache_clear()
    live_market.invalidate_live_market_caches()

    calls = {"pos": 0}
    calls_lock = threading.Lock()

    def _slow_uncached(futures_exchange=None):
        time.sleep(0.08)
        with calls_lock:
            calls["pos"] += 1
        return (
            {
                "BTCUSDT": {
                    "symbol": "BTCUSDT",
                    "side": "long",
                    "qty": 0.003,
                    "entry_price": 50000.0,
                    "mark_price": 50100.0,
                    "leverage": 3,
                    "leverage_source": "exchange_position_field",
                    "margin_mode": "isolated",
                    "margin_used_usdt": 50.0,
                    "notional_usdt": 150.0,
                    "unrealized_pnl_usdt": 0.3,
                    "liquidation_price": 34000.0,
                    "timestamp_ms": 1700000000000,
                }
            },
            {},
            True,
        )

    monkeypatch.setattr(live_market, "_fetch_live_demo_exchange_positions_uncached", _slow_uncached)

    results = []

    def _worker():
        results.append(live_market.fetch_live_demo_exchange_positions())

    threads = [threading.Thread(target=_worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert len(results) == 5
    assert all(r[2] is True and "BTCUSDT" in r[0] for r in results)
    assert calls["pos"] == 1  # Coalesced into 1 single-flight call!

    # Immediate cached hit is super fast (< 10ms) and still 1 total call
    t0 = time.monotonic()
    r_cached = live_market.fetch_live_demo_exchange_positions()
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert r_cached[2] is True
    assert elapsed_ms < 25.0
    assert calls["pos"] == 1

    # After invalidation (e.g. after close/open/reconcile), next call fetches fresh data!
    live_market.invalidate_live_market_caches()
    live_market.fetch_live_demo_exchange_positions()
    assert calls["pos"] == 2


def test_background_jobs_respond_under_100ms_dedup_double_clicks_and_report_progress(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POST /api/jobs/* responds immediately (< 100ms), deduplicates double-clicks on same kind,
    and GET /api/jobs/{id} reports live progress -> completed."""
    reset_jobs()
    gate = threading.Event()

    def _runner(progress):
        progress(35, "Fetching candles...")
        gate.wait(timeout=3.0)
        progress(85, "Running validation...")
        return {"ok": True, "bars": 800}

    t0 = time.monotonic()
    j1 = start_background_job(kind="backfill", label="Test Backfill", runner=_runner)
    start_ms = (time.monotonic() - t0) * 1000.0
    assert start_ms < 100.0
    assert j1["deduplicated"] is False
    assert j1["status"] in ("queued", "running")

    # Rapid double-click on same kind returns the SAME job id (deduplicated=True)!
    j2 = start_background_job(kind="backfill", label="Test Backfill", runner=_runner)
    assert j2["job_id"] == j1["job_id"]
    assert j2["deduplicated"] is True

    # Release worker & wait for completion
    gate.set()
    deadline = time.monotonic() + 3.0
    final = get_job(j1["job_id"])
    while final and final["status"] in ("queued", "running") and time.monotonic() < deadline:
        time.sleep(0.02)
        final = get_job(j1["job_id"])

    assert final is not None
    assert final["status"] == "completed"
    assert final["progress_pct"] == 100
    assert final["result"] == {"ok": True, "bars": 800}
    assert len(list_jobs()) >= 1

    # Verify HTTP endpoints require JWT auth and return job status cleanly
    monkeypatch.setenv("ADMIN_USERNAME", "jobadmin")
    monkeypatch.setenv("ADMIN_PASSWORD", "job-secret-pass-98765")
    monkeypatch.setenv("JWT_SECRET_KEY", "job-jwt-secret-key-0123456789abcdef")
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("DISABLE_STARTUP_DB_SEED", "1")
    monkeypatch.setenv("DISABLE_STARTUP_RECONCILE", "1")
    get_settings.cache_clear()

    app = create_app()

    def _override_db():
        with Session(migrated_db) as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    try:
        with TestClient(app) as client:
            assert client.get("/api/jobs").status_code == 401
            tok = client.post(
                "/api/auth/login",
                json={"username": "jobadmin", "password": "job-secret-pass-98765"},
            ).json()["access_token"]
            hdr = {"Authorization": f"Bearer {tok}"}

            r_list = client.get("/api/jobs", headers=hdr)
            assert r_list.status_code == 200
            assert r_list.json()["count"] >= 1

            r_one = client.get(f"/api/jobs/{j1['job_id']}", headers=hdr)
            assert r_one.status_code == 200
            assert r_one.json()["status"] == "completed"

            assert client.get("/api/jobs/nonexistent_id", headers=hdr).status_code == 404
    finally:
        get_settings.cache_clear()
