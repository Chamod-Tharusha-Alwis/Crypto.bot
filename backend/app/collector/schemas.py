"""Schemas and timeframe helpers for Module 1 data collection."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

TIMEFRAME_DELTAS: dict[str, timedelta] = {
    "1m": timedelta(minutes=1),
    "5m": timedelta(minutes=5),
    "15m": timedelta(minutes=15),
    "30m": timedelta(minutes=30),
    "1h": timedelta(hours=1),
    "4h": timedelta(hours=4),
    "1d": timedelta(days=1),
}


def timeframe_to_timedelta(timeframe: str) -> timedelta:
    tf = timeframe.strip().lower()
    if tf not in TIMEFRAME_DELTAS:
        raise ValueError(
            f"Unsupported timeframe {timeframe!r}. Supported: {sorted(TIMEFRAME_DELTAS)}"
        )
    return TIMEFRAME_DELTAS[tf]


def ensure_utc(dt: datetime) -> datetime:
    """Normalize a datetime to timezone-aware UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class CandleRecord:
    symbol: str
    market_type: str
    timeframe: str
    open_time: datetime
    close_time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    source: str


@dataclass(frozen=True)
class FundingRateRecord:
    symbol: str
    funding_time: datetime
    funding_rate: float
    mark_price: float | None
    source: str


@dataclass(frozen=True)
class IngestionReport:
    symbol: str
    market_type: str
    timeframe: str
    source: str
    rows_fetched: int
    rows_closed_valid: int
    open_candles_dropped: int
    invalid_candles_dropped: int
    rows_inserted: int
    duplicates_found: int
    gaps_found: int
    gap_details: list[dict[str, str]] = field(default_factory=list)
