"""Read-only REAL public Binance market history collector for training & backtesting ONLY.

SAFETY INVARIANT:
- Strictly READ-ONLY public GET endpoints (`data-api.binance.vision` / public historical klines)
  with ZERO API keys, ZERO authentication headers, and ZERO order/account endpoints.
- ALL order execution remains 100% locked to Binance Demo (`demo-fapi.binance.com` / `demo-api.binance.com`).
"""

from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import urlparse

import httpx

from app.collector.schemas import CandleRecord
from app.safety import MARKET_TYPE_FUTURES, MARKET_TYPE_SPOT, SafetyViolationError

PUBLIC_HISTORY_SPOT_KLINES_URL = "https://data-api.binance.vision/api/v3/klines"
PUBLIC_HISTORY_FUTURES_KLINES_URL = "https://fapi.binance.com/fapi/v1/klines"
PUBLIC_HISTORY_FUNDING_URL = "https://fapi.binance.com/fapi/v1/fundingRate"

ALLOWED_PUBLIC_HISTORY_PATHS: frozenset[tuple[str, str]] = frozenset(
    {
        ("data-api.binance.vision", "/api/v3/klines"),
        ("fapi.binance.com", "/fapi/v1/klines"),
        ("fapi.binance.com", "/fapi/v1/fundingRate"),
    }
)


def assert_read_only_public_history_url(url: str) -> None:
    """Allow ONLY read-only public Binance historical klines/fundingRate URLs (never order/account endpoints)."""
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or (host, parsed.path) not in ALLOWED_PUBLIC_HISTORY_PATHS:
        raise SafetyViolationError(
            f"Blocked non-public-history URL {url!r}. Only read-only historical klines/fundingRate are permitted."
        )


def fetch_real_public_market_klines(
    symbol: str,
    market_type: str = MARKET_TYPE_FUTURES,
    timeframe: str = "30m",
    limit: int = 1000,
    end_time_ms: int | None = None,
    client: httpx.Client | None = None,
) -> list[CandleRecord]:
    """Fetch real historical OHLCV candles from public Binance market data (no keys, read-only)
    so Strategy Lab & model training never overfit to synthetic Binance Demo testnet price spikes."""
    sym = symbol.upper().strip()
    url = (
        PUBLIC_HISTORY_FUTURES_KLINES_URL
        if market_type == MARKET_TYPE_FUTURES
        else PUBLIC_HISTORY_SPOT_KLINES_URL
    )
    assert_read_only_public_history_url(url)

    params: dict[str, str | int] = {
        "symbol": sym,
        "interval": timeframe,
        "limit": max(1, min(int(limit), 1000)),
    }
    if end_time_ms is not None:
        params["endTime"] = int(end_time_ms)

    owns = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        resp = http.get(url, params=params)
        resp.raise_for_status()
        raw = resp.json()
    finally:
        if owns:
            http.close()

    out: list[CandleRecord] = []
    if not isinstance(raw, list):
        return out
    for row in raw:
        if not isinstance(row, list) or len(row) < 7:
            continue
        open_dt = datetime.fromtimestamp(int(row[0]) / 1000.0, tz=timezone.utc)
        close_dt = datetime.fromtimestamp(int(row[6]) / 1000.0, tz=timezone.utc)
        out.append(
            CandleRecord(
                symbol=sym,
                market_type=market_type,
                timeframe=timeframe,
                open_time=open_dt,
                close_time=close_dt,
                open=float(row[1]),
                high=float(row[2]),
                low=float(row[3]),
                close=float(row[4]),
                volume=float(row[5]),
                source="binance_real_public_history",
            )
        )
    return out
