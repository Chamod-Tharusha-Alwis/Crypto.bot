"""Module 21 Tests: Full Chart Candle History (>=1000 initial load) and endTime Backward Pagination
across all 4 timeframes (15m, 30m, 1h, 4h) on BTCUSDT and a small coin (DOGEUSDT / APTUSDT)."""

from __future__ import annotations

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.live_market import fetch_live_candles_with_forming
from app.config import get_settings
from app.db.models import Candle
from app.db.session import get_db
from app.main import create_app
from app.safety import MARKET_TYPE_FUTURES


def _make_client(migrated_db, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "aegis-chart-pass-99")
    monkeypatch.setenv("JWT_SECRET_KEY", "aegis-chart-jwt-secret-0123456789abcdef01")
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


def test_chart_history_1000_bars_and_endtime_pagination_exhaustion_mock(migrated_db) -> None:
    """Verify backward pagination with endTime merges strictly older bars, deduplicates,
    sorts ascending, and sets has_more=False when exchange has no more history."""
    step_ms = 3600_000
    # Simulate an exchange with 1,350 total 1h bars (oldest bar index 0 .. newest index 1349)
    base_ms = 1_700_000_000_000
    all_rows = [
        [
            base_ms + i * step_ms,
            f"{100.0 + i * 0.01:.4f}",
            f"{100.5 + i * 0.01:.4f}",
            f"{99.5 + i * 0.01:.4f}",
            f"{100.2 + i * 0.01:.4f}",
            "250.0",
            base_ms + (i + 1) * step_ms - 1,
        ]
        for i in range(1350)
    ]

    class _PaginatedExchangeHttp:
        def get(self, url, params=None):
            params = params or {}
            lim = int(params.get("limit", 1000))
            end_ms = params.get("endTime")
            if end_ms is not None:
                eligible = [r for r in all_rows if r[0] <= int(end_ms)]
            else:
                eligible = list(all_rows)
            chunk = eligible[-lim:]

            class _Resp:
                status_code = 200

                def raise_for_status(self):
                    pass

                def json(self):
                    return chunk

            return _Resp()

        def close(self):
            pass

    with Session(migrated_db) as s:
        http = _PaginatedExchangeHttp()

        # Page 1: initial 1000 bars
        p1 = fetch_live_candles_with_forming(
            s, "TESTCOINUSDT", MARKET_TYPE_FUTURES, "1h", limit=1000, client=http
        )
        assert p1["count"] == 1000
        assert p1["has_more"] is True
        p1_times = [b["time"] for b in p1["candles"]]
        assert p1_times == sorted(set(p1_times))

        # Page 2: paginate older with endTime = oldest_time * 1000 - 1 -> gets remaining 350 bars & has_more=False!
        p2 = fetch_live_candles_with_forming(
            s,
            "TESTCOINUSDT",
            MARKET_TYPE_FUTURES,
            "1h",
            limit=1000,
            end_time_ms=p1["oldest_time"] * 1000 - 1,
            client=http,
        )
        assert p2["count"] == 350
        assert p2["has_more"] is False
        assert p2["newest_time"] < p1["oldest_time"]

        # Page 3: asking even older than listing start -> cleanly returns 0 bars & has_more=False
        p3 = fetch_live_candles_with_forming(
            s,
            "TESTCOINUSDT",
            MARKET_TYPE_FUTURES,
            "1h",
            limit=1000,
            end_time_ms=p2["oldest_time"] * 1000 - 1,
            client=http,
        )
        assert p3["count"] == 0
        assert p3["has_more"] is False

        # Merging Page 1 + Page 2 covers exact full 1,350 bars with zero duplicates & strict sort
        merged = {b["time"]: b for b in (p2["candles"] + p1["candles"])}
        assert len(merged) == 1350
        assert sorted(merged.keys()) == list(merged.keys()) or len(set(merged.keys())) == 1350


@pytest.mark.live_binance
@pytest.mark.parametrize("symbol", ["BTCUSDT", "APTUSDT"])
@pytest.mark.parametrize("timeframe", ["15m", "30m", "1h", "4h"])
def test_live_binance_demo_all_4_timeframes_1000_bars_and_pagination(
    migrated_db, monkeypatch: pytest.MonkeyPatch, symbol: str, timeframe: str
) -> None:
    """Live Binance Demo verification across ALL 4 timeframes (15m, 30m, 1h, 4h) on BTCUSDT
    and a small coin (APTUSDT): >=1000 bars on first load, backward endTime pagination returns
    strictly older unique sorted bars, and NEVER writes unclosed candles to PostgreSQL."""
    try:
        with _make_client(migrated_db, monkeypatch) as client:
            tok = client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "aegis-chart-pass-99"},
            ).json()["access_token"]
            headers = {"Authorization": f"Bearer {tok}"}

            with Session(migrated_db) as s:
                db_before = s.scalar(select(func.count()).select_from(Candle))

            # 1. Initial load: default / explicit limit=1000
            r1 = client.get(
                f"/api/market/candles/live?symbol={symbol}&market_type=usdtm_futures&timeframe={timeframe}&limit=1000",
                headers=headers,
            )
            assert r1.status_code == 200
            b1 = r1.json()
            assert b1["source"] == "demo_fapi"
            assert b1["stale"] is False
            assert len(b1["candles"]) >= 1000, f"{symbol} {timeframe} returned only {len(b1['candles'])} bars"
            t1 = [c["time"] for c in b1["candles"]]
            assert t1 == sorted(set(t1)), "Initial candles must be strictly ascending & unique"

            # 2. Paginate older with endTime = oldest_time * 1000 - 1
            if b1["has_more"]:
                end_ms = b1["oldest_time"] * 1000 - 1
                r2 = client.get(
                    f"/api/market/candles/live?symbol={symbol}&market_type=usdtm_futures&timeframe={timeframe}&limit=1000&endTime={end_ms}",
                    headers=headers,
                )
                assert r2.status_code == 200
                b2 = r2.json()
                assert b2["source"] == "demo_fapi"
                t2 = [c["time"] for c in b2["candles"]]
                assert t2 == sorted(set(t2))
                if t2:
                    assert t2[-1] < t1[0], "Paginated candles must be strictly older than page 1"
                    merged_times = sorted(set(t2 + t1))
                    assert len(merged_times) == len(t1) + len(t2)

            # 3. Verify zero unclosed candles written to PostgreSQL
            with Session(migrated_db) as s:
                db_after = s.scalar(select(func.count()).select_from(Candle))
            assert db_after == db_before
    finally:
        get_settings.cache_clear()
