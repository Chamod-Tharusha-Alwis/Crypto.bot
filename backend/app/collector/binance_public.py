"""Binance Demo public market data fetcher (USDT-M futures klines, spot klines, funding rates).

Strictly enforces ALLOWED_BINANCE_DEMO_HOSTS (demo-fapi.binance.com and demo-api.binance.com).
Mainnet endpoints are never used.
"""

from __future__ import annotations

from datetime import datetime, timezone

import httpx

from app.collector.schemas import (
    CandleRecord,
    FundingRateRecord,
    ensure_utc,
    timeframe_to_timedelta,
)
from app.safety import MARKET_TYPE_FUTURES, MARKET_TYPE_SPOT, assert_binance_demo_url

BINANCE_DEMO_FUTURES_KLINES_URL = "https://demo-fapi.binance.com/fapi/v1/klines"
BINANCE_DEMO_FUTURES_FUNDING_URL = "https://demo-fapi.binance.com/fapi/v1/fundingRate"
BINANCE_DEMO_SPOT_KLINES_URL = "https://demo-api.binance.com/api/v3/klines"


def _ms_to_utc(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)


def fetch_binance_klines(
    symbol: str = "BTCUSDT",
    market_type: str = MARKET_TYPE_FUTURES,
    timeframe: str = "1h",
    limit: int = 500,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    client: httpx.Client | None = None,
) -> list[CandleRecord]:
    """Fetch OHLCV candles from Binance Demo API (futures or spot kept strictly separate)."""
    if market_type == MARKET_TYPE_FUTURES:
        url = BINANCE_DEMO_FUTURES_KLINES_URL
        source = "binance_demo_futures"
    elif market_type == MARKET_TYPE_SPOT:
        url = BINANCE_DEMO_SPOT_KLINES_URL
        source = "binance_demo_spot"
    else:
        raise ValueError(f"Binance fetcher only supports usdtm_futures or spot; got {market_type!r}")

    assert_binance_demo_url(url)
    step = timeframe_to_timedelta(timeframe)

    params: dict[str, object] = {
        "symbol": symbol.upper(),
        "interval": timeframe.lower(),
        "limit": min(max(int(limit), 1), 1000),
    }
    if start_time is not None:
        params["startTime"] = int(ensure_utc(start_time).timestamp() * 1000)
    if end_time is not None:
        params["endTime"] = int(ensure_utc(end_time).timestamp() * 1000)

    owns_client = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        resp = http.get(url, params=params)
        resp.raise_for_status()
        raw_rows = resp.json()
    finally:
        if owns_client:
            http.close()

    candles: list[CandleRecord] = []
    for row in raw_rows:
        open_t = _ms_to_utc(int(row[0]))
        # Binance close_time is open_time + step - 1ms; canonical UTC bar end is open_time + step.
        close_t = open_t + step
        candles.append(
            CandleRecord(
                symbol=symbol.upper(),
                market_type=market_type,
                timeframe=timeframe.lower(),
                open_time=open_t,
                close_time=close_t,
                open=float(row[1]),
                high=float(row[2]),
                low=float(row[3]),
                close=float(row[4]),
                volume=float(row[5]),
                source=source,
            )
        )
    return candles


def fetch_binance_funding_rates(
    symbol: str = "BTCUSDT",
    limit: int = 200,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    client: httpx.Client | None = None,
) -> list[FundingRateRecord]:
    """Fetch 8h USDT-M perpetual funding rate history from demo-fapi.binance.com."""
    url = BINANCE_DEMO_FUTURES_FUNDING_URL
    assert_binance_demo_url(url)

    params: dict[str, object] = {
        "symbol": symbol.upper(),
        "limit": min(max(int(limit), 1), 1000),
    }
    if start_time is not None:
        params["startTime"] = int(ensure_utc(start_time).timestamp() * 1000)
    if end_time is not None:
        params["endTime"] = int(ensure_utc(end_time).timestamp() * 1000)

    owns_client = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        resp = http.get(url, params=params)
        resp.raise_for_status()
        raw_rows = resp.json()
    finally:
        if owns_client:
            http.close()

    records: list[FundingRateRecord] = []
    for item in raw_rows:
        mark_raw = item.get("markPrice")
        mark_price = float(mark_raw) if mark_raw not in (None, "") else None
        records.append(
            FundingRateRecord(
                symbol=str(item["symbol"]).upper(),
                funding_time=_ms_to_utc(int(item["fundingTime"])),
                funding_rate=float(item["fundingRate"]),
                mark_price=mark_price,
                source="binance_demo_futures",
            )
        )
    return records
