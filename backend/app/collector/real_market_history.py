"""Read-only REAL public Binance market history collector for training & backtesting ONLY.

SAFETY INVARIANT:
- Strictly READ-ONLY public GET endpoints (`data-api.binance.vision` / public historical klines)
  with ZERO API keys, ZERO authentication headers, and ZERO order/account endpoints.
- ALL order execution remains 100% locked to Binance Demo (`demo-fapi.binance.com` / `demo-api.binance.com`).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.collector.schemas import CandleRecord, FundingRateRecord, timeframe_to_timedelta
from app.collector.service import ingest_candles, ingest_funding_rates
from app.db.models import Candle
from app.safety import MARKET_TYPE_FUTURES, MARKET_TYPE_SPOT, SafetyViolationError

REAL_BINANCE_HISTORY_SOURCE = "binance_real_public_history"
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
                source=REAL_BINANCE_HISTORY_SOURCE,
            )
        )
    return out


def fetch_real_binance_history_range(
    symbol: str,
    market_type: str = MARKET_TYPE_FUTURES,
    timeframe: str = "30m",
    days: int = 200,
    now_utc: datetime | None = None,
    client: httpx.Client | None = None,
) -> list[CandleRecord]:
    """Paginate backward across read-only public Binance historical klines to collect >= `days`
    of real closed UTC candles (e.g. 200 days so purged walk-forward OOS spans >= 90 days)."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    step = timeframe_to_timedelta(timeframe)
    target_start = now - timedelta(days=max(1, int(days)))
    cursor_end_ms = int(now.timestamp() * 1000)

    by_open: dict[datetime, CandleRecord] = {}
    owns = client is None
    http = client or httpx.Client(timeout=20.0)
    try:
        max_pages = max(1, int((days * 86400) / max(1, step.total_seconds()) / 950) + 3)
        for _ in range(min(max_pages, 40)):
            batch = fetch_real_public_market_klines(
                symbol=symbol,
                market_type=market_type,
                timeframe=timeframe,
                limit=1000,
                end_time_ms=cursor_end_ms,
                client=http,
            )
            if not batch:
                break
            oldest_open: datetime | None = None
            for rec in batch:
                if rec.close_time <= now:
                    by_open[rec.open_time] = rec
                if oldest_open is None or rec.open_time < oldest_open:
                    oldest_open = rec.open_time
            if oldest_open is None or oldest_open <= target_start or len(batch) < 1000:
                break
            cursor_end_ms = int(oldest_open.timestamp() * 1000) - 1
    finally:
        if owns:
            http.close()

    return [by_open[k] for k in sorted(by_open.keys()) if k >= target_start]


def fetch_real_binance_funding_history(
    symbol: str,
    days: int = 200,
    now_utc: datetime | None = None,
    client: httpx.Client | None = None,
) -> list[FundingRateRecord]:
    """Fetch read-only real public 8h funding rates from fapi.binance.com/fapi/v1/fundingRate."""
    assert_read_only_public_history_url(PUBLIC_HISTORY_FUNDING_URL)
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    start_ms = int((now - timedelta(days=max(1, int(days)))).timestamp() * 1000)
    end_ms = int(now.timestamp() * 1000)
    sym = symbol.upper().strip()

    owns = client is None
    http = client or httpx.Client(timeout=15.0)
    records: list[FundingRateRecord] = []
    try:
        resp = http.get(
            PUBLIC_HISTORY_FUNDING_URL,
            params={"symbol": sym, "startTime": start_ms, "endTime": end_ms, "limit": 1000},
        )
        resp.raise_for_status()
        raw = resp.json()
        if isinstance(raw, list):
            for item in raw:
                if not isinstance(item, dict) or "fundingTime" not in item:
                    continue
                ft = datetime.fromtimestamp(int(item["fundingTime"]) / 1000.0, tz=timezone.utc)
                mp_raw = item.get("markPrice")
                records.append(
                    FundingRateRecord(
                        symbol=sym,
                        funding_time=ft,
                        funding_rate=float(item.get("fundingRate", 0.0)),
                        mark_price=float(mp_raw) if mp_raw not in (None, "") else None,
                        source=REAL_BINANCE_HISTORY_SOURCE,
                    )
                )
    finally:
        if owns:
            http.close()
    return records


def ensure_real_binance_history_in_db(
    session: Session,
    symbols: list[str],
    market_type: str = MARKET_TYPE_FUTURES,
    timeframe: str = "30m",
    min_days: int = 200,
    now_utc: datetime | None = None,
    client: httpx.Client | None = None,
) -> dict[str, int]:
    """Ensure PostgreSQL has >= `min_days` of real public Binance closed candles for each symbol.
    Returns {symbol: rows_inserted}. Never writes unclosed bars or demo-exchange bars."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    inserted_by_sym: dict[str, int] = {}

    for raw_sym in symbols:
        sym = raw_sym.upper().strip()
        row = session.execute(
            select(
                func.min(Candle.open_time).label("mn"),
                func.max(Candle.close_time).label("mx"),
                func.count(Candle.open_time).label("cnt"),
            ).where(
                Candle.symbol == sym,
                Candle.market_type == market_type,
                Candle.timeframe == timeframe,
                Candle.source == REAL_BINANCE_HISTORY_SOURCE,
            )
        ).one()
        span_days = 0.0
        if row.mn is not None and row.mx is not None:
            mn = row.mn.replace(tzinfo=timezone.utc) if row.mn.tzinfo is None else row.mn
            mx = row.mx.replace(tzinfo=timezone.utc) if row.mx.tzinfo is None else row.mx
            span_days = (mx - mn).total_seconds() / 86400.0
        if span_days >= float(min_days) - 5.0 and int(row.cnt or 0) >= 200:
            inserted_by_sym[sym] = 0
            continue
        try:
            recs = fetch_real_binance_history_range(
                symbol=sym,
                market_type=market_type,
                timeframe=timeframe,
                days=min_days,
                now_utc=now,
                client=client,
            )
            if recs:
                res = ingest_candles(
                    session,
                    recs,
                    symbol=sym,
                    market_type=market_type,
                    timeframe=timeframe,
                    source=REAL_BINANCE_HISTORY_SOURCE,
                    now_utc=now,
                )
                inserted_by_sym[sym] = int(res.rows_inserted)
            else:
                inserted_by_sym[sym] = 0
            if market_type == MARKET_TYPE_FUTURES:
                fr = fetch_real_binance_funding_history(sym, days=min_days, now_utc=now, client=client)
                if fr:
                    ingest_funding_rates(session, fr, symbol=sym, source=REAL_BINANCE_HISTORY_SOURCE)
        except Exception:
            inserted_by_sym[sym] = 0
    return inserted_by_sym
