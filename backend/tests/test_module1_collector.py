"""Tests for Module 1: Data collector, closed UTC candles, spot/futures separation,
gap & duplicate checks, funding rates, MQL5 EA demo endpoint, and live Binance Demo public fetch."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.collector.binance_public import fetch_binance_funding_rates, fetch_binance_klines
from app.collector.quality import detect_candle_gaps, filter_closed_utc_candles, is_xauusd_market_open
from app.collector.schemas import CandleRecord, FundingRateRecord
from app.collector.service import (
    ingest_candles,
    ingest_funding_rates,
    load_candles_df,
    load_funding_rates_df,
)
from app.config import get_settings
from app.db.models import DataQualityLog
from app.db.session import get_db
from app.main import create_app
from app.safety import MARKET_TYPE_FUTURES, MARKET_TYPE_MT5_DEMO, MARKET_TYPE_SPOT


def _make_candle(
    symbol: str,
    market_type: str,
    open_time: datetime,
    close: float = 50000.0,
    source: str = "binance_demo_futures",
) -> CandleRecord:
    return CandleRecord(
        symbol=symbol,
        market_type=market_type,
        timeframe="1h",
        open_time=open_time,
        close_time=open_time + timedelta(hours=1),
        open=close - 50.0,
        high=close + 100.0,
        low=close - 100.0,
        close=close,
        volume=10.5,
        source=source,
    )


def test_closed_candles_only_and_utc_normalization() -> None:
    now = datetime(2026, 5, 1, 12, 30, tzinfo=timezone.utc)
    # Closed bar: 11:00 -> 12:00 UTC (provided in +02:00 offset to verify UTC normalization)
    tz_plus2 = timezone(timedelta(hours=2))
    closed_bar = _make_candle(
        "BTCUSDT", MARKET_TYPE_FUTURES, datetime(2026, 5, 1, 13, 0, tzinfo=tz_plus2)
    )
    # Open/in-progress bar: 12:00 -> 13:00 UTC (close_time > now)
    open_bar = _make_candle("BTCUSDT", MARKET_TYPE_FUTURES, datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc))
    # Invalid OHLC bar (high < close)
    bad_bar = CandleRecord(
        symbol="BTCUSDT",
        market_type=MARKET_TYPE_FUTURES,
        timeframe="1h",
        open_time=datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc),
        close_time=datetime(2026, 5, 1, 11, 0, tzinfo=timezone.utc),
        open=100.0,
        high=90.0,
        low=80.0,
        close=95.0,
        volume=1.0,
        source="test",
    )

    valid, open_dropped, invalid_dropped = filter_closed_utc_candles(
        [closed_bar, open_bar, bad_bar], now_utc=now
    )
    assert len(valid) == 1
    assert open_dropped == 1
    assert invalid_dropped == 1
    assert valid[0].open_time == datetime(2026, 5, 1, 11, 0, tzinfo=timezone.utc)
    assert valid[0].open_time.tzinfo == timezone.utc


def test_gap_detection_crypto_24x7_vs_xauusd_weekends() -> None:
    # Crypto 24/7: missing 1h bar at 02:00 UTC is a gap.
    t0 = datetime(2026, 5, 1, 0, 0, tzinfo=timezone.utc)
    crypto_times = [t0, t0 + timedelta(hours=1), t0 + timedelta(hours=3)]
    crypto_gaps = detect_candle_gaps(crypto_times, "1h", MARKET_TYPE_FUTURES)
    assert len(crypto_gaps) == 1
    assert crypto_gaps[0]["missing_open_time"] == (t0 + timedelta(hours=2)).isoformat()

    # XAUUSD weekend (Fri 2026-05-01 21:00 -> Sun 2026-05-03 22:00 UTC): NOT a gap!
    fri_21 = datetime(2026, 5, 1, 21, 0, tzinfo=timezone.utc)
    sun_22 = datetime(2026, 5, 3, 22, 0, tzinfo=timezone.utc)
    assert is_xauusd_market_open(fri_21) is True
    assert is_xauusd_market_open(datetime(2026, 5, 2, 12, 0, tzinfo=timezone.utc)) is False
    assert is_xauusd_market_open(sun_22) is True
    assert detect_candle_gaps([fri_21, sun_22], "1h", MARKET_TYPE_MT5_DEMO) == []

    # XAUUSD weekday missing bar (Mon 10:00 -> Mon 12:00 UTC): IS a gap!
    mon_10 = datetime(2026, 5, 4, 10, 0, tzinfo=timezone.utc)
    mon_12 = datetime(2026, 5, 4, 12, 0, tzinfo=timezone.utc)
    xau_gaps = detect_candle_gaps([mon_10, mon_12], "1h", MARKET_TYPE_MT5_DEMO)
    assert len(xau_gaps) == 1
    assert xau_gaps[0]["missing_open_time"] == datetime(2026, 5, 4, 11, 0, tzinfo=timezone.utc).isoformat()


def test_ingest_separates_spot_and_futures_and_logs_duplicates_and_gaps(migrated_db) -> None:
    t0 = datetime(2026, 5, 1, 0, 0, tzinfo=timezone.utc)
    now = t0 + timedelta(hours=10)

    # Batch has: 00:00, 01:00, duplicate 01:00, gap at 02:00, 03:00
    fut_batch = [
        _make_candle("BTCUSDT", MARKET_TYPE_FUTURES, t0, close=50000.0),
        _make_candle("BTCUSDT", MARKET_TYPE_FUTURES, t0 + timedelta(hours=1), close=50100.0),
        _make_candle("BTCUSDT", MARKET_TYPE_FUTURES, t0 + timedelta(hours=1), close=50100.0),
        _make_candle("BTCUSDT", MARKET_TYPE_FUTURES, t0 + timedelta(hours=3), close=50300.0),
    ]
    spot_batch = [
        _make_candle("BTCUSDT", MARKET_TYPE_SPOT, t0, close=49990.0, source="binance_demo_spot"),
        _make_candle(
            "BTCUSDT", MARKET_TYPE_SPOT, t0 + timedelta(hours=1), close=50090.0, source="binance_demo_spot"
        ),
    ]

    with Session(migrated_db) as session:
        rep_fut = ingest_candles(
            session, fut_batch, "BTCUSDT", MARKET_TYPE_FUTURES, "1h", "binance_demo_futures", now_utc=now
        )
        assert rep_fut.rows_inserted == 3
        assert rep_fut.duplicates_found == 1
        assert rep_fut.gaps_found == 1

        # Re-ingesting identical batch inserts 0 rows and flags all as duplicates.
        rep_fut_again = ingest_candles(
            session, fut_batch, "BTCUSDT", MARKET_TYPE_FUTURES, "1h", "binance_demo_futures", now_utc=now
        )
        assert rep_fut_again.rows_inserted == 0
        assert rep_fut_again.duplicates_found == 4

        # Spot data stored separately for same symbol/timeframe/open_time.
        rep_spot = ingest_candles(
            session, spot_batch, "BTCUSDT", MARKET_TYPE_SPOT, "1h", "binance_demo_spot", now_utc=now
        )
        assert rep_spot.rows_inserted == 2
        assert rep_spot.gaps_found == 0

        df_fut = load_candles_df(session, "BTCUSDT", MARKET_TYPE_FUTURES, "1h")
        df_spot = load_candles_df(session, "BTCUSDT", MARKET_TYPE_SPOT, "1h")
        assert len(df_fut) == 3
        assert len(df_spot) == 2
        assert df_fut.iloc[0]["close"] == 50000.0
        assert df_spot.iloc[0]["close"] == 49990.0

        dq_logs = session.scalars(select(DataQualityLog)).all()
        assert len(dq_logs) == 3


def test_funding_rate_ingestion_and_deduplication(migrated_db) -> None:
    t0 = datetime(2026, 5, 1, 0, 0, tzinfo=timezone.utc)
    records = [
        FundingRateRecord("BTCUSDT", t0, 0.0001, 50000.0, "binance_demo_futures"),
        FundingRateRecord("BTCUSDT", t0, 0.0001, 50000.0, "binance_demo_futures"),
        FundingRateRecord("BTCUSDT", t0 + timedelta(hours=8), -0.00005, 49800.0, "binance_demo_futures"),
    ]
    with Session(migrated_db) as session:
        res1 = ingest_funding_rates(session, records, "BTCUSDT")
        assert res1 == {"rows_fetched": 3, "rows_inserted": 2, "duplicates_found": 1}
        res2 = ingest_funding_rates(session, records, "BTCUSDT")
        assert res2 == {"rows_fetched": 3, "rows_inserted": 0, "duplicates_found": 3}

        df = load_funding_rates_df(session, "BTCUSDT")
        assert len(df) == 2
        assert df.iloc[1]["funding_rate"] == pytest.approx(-0.00005)


def test_mql5_ea_bridge_enforces_token_demo_mode_and_closed_candles(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MT5_EA_BRIDGE_TOKEN", "test-ea-secret-token")
    get_settings.cache_clear()

    app = create_app()

    def _override_db():
        with Session(migrated_db) as s:
            yield s

    app.dependency_overrides[get_db] = _override_db

    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    closed_t1 = (now - timedelta(hours=2)).isoformat()
    closed_t2 = (now - timedelta(hours=1)).isoformat()
    open_t3 = now.isoformat()  # close_time = now + 1h > now -> MUST be dropped

    payload = {
        "account_trade_mode": 0,  # DEMO
        "account_login": "123456",
        "symbol": "XAUUSD",
        "timeframe": "1h",
        "candles": [
            {"open_time_utc": closed_t1, "open": 2650.0, "high": 2655.0, "low": 2648.0, "close": 2652.0, "volume": 100},
            {"open_time_utc": closed_t2, "open": 2652.0, "high": 2658.0, "low": 2651.0, "close": 2657.0, "volume": 120},
            {"open_time_utc": open_t3, "open": 2657.0, "high": 2660.0, "low": 2656.0, "close": 2659.0, "volume": 30},
        ],
    }

    try:
        with TestClient(app) as client:
            # 1. Missing/invalid token rejected with 401
            assert client.post("/api/mt5-ea/candles", json=payload).status_code == 401
            assert (
                client.post(
                    "/api/mt5-ea/candles",
                    json=payload,
                    headers={"X-MT5-Bridge-Token": "wrong"},
                ).status_code
                == 401
            )

            # 2. Non-demo MT5 account (REAL=2) rejected with 403
            real_payload = {**payload, "account_trade_mode": 2}
            resp_real = client.post(
                "/api/mt5-ea/candles",
                json=real_payload,
                headers={"X-MT5-Bridge-Token": "test-ea-secret-token"},
            )
            assert resp_real.status_code == 403

            # 3. Demo account succeeds, drops open candle, stores 2 closed candles
            resp_ok = client.post(
                "/api/mt5-ea/candles",
                json=payload,
                headers={"X-MT5-Bridge-Token": "test-ea-secret-token"},
            )
            assert resp_ok.status_code == 200
            body = resp_ok.json()
            assert body["market_type"] == MARKET_TYPE_MT5_DEMO
            assert body["rows_inserted"] == 2
            assert body["open_candles_dropped"] == 1
    finally:
        get_settings.cache_clear()


@pytest.mark.live_binance
def test_live_binance_demo_public_fetch_into_postgres(migrated_db) -> None:
    """Real network verification against demo-fapi.binance.com and demo-api.binance.com."""
    fut_candles = fetch_binance_klines("BTCUSDT", MARKET_TYPE_FUTURES, "1h", limit=10)
    spot_candles = fetch_binance_klines("BTCUSDT", MARKET_TYPE_SPOT, "1h", limit=10)
    funding = fetch_binance_funding_rates("BTCUSDT", limit=5)

    assert len(fut_candles) >= 5
    assert len(spot_candles) >= 5
    assert len(funding) >= 3

    with Session(migrated_db) as session:
        rep_f = ingest_candles(
            session, fut_candles, "BTCUSDT", MARKET_TYPE_FUTURES, "1h", "binance_demo_futures"
        )
        rep_s = ingest_candles(
            session, spot_candles, "BTCUSDT", MARKET_TYPE_SPOT, "1h", "binance_demo_spot"
        )
        rep_fr = ingest_funding_rates(session, funding, "BTCUSDT")

        assert rep_f.rows_inserted >= 5
        assert rep_s.rows_inserted >= 5
        assert rep_fr["rows_inserted"] >= 3
        assert rep_f.gaps_found == 0
        assert rep_s.gaps_found == 0
