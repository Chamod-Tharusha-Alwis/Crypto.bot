"""Data quality checks: closed-candle UTC filtering, OHLC validation, duplicates, and gaps."""

from __future__ import annotations

from datetime import datetime, timezone

from app.collector.schemas import CandleRecord, ensure_utc, timeframe_to_timedelta
from app.safety import ALLOWED_MARKET_TYPES, MARKET_TYPE_MT5_DEMO


def is_xauusd_market_open(dt_utc: datetime) -> bool:
    """Standard spot-gold / FX market hours in UTC: closed Fri 22:00 UTC through Sun 22:00 UTC."""
    dt = ensure_utc(dt_utc)
    wd = dt.weekday()  # Mon=0 .. Fri=4, Sat=5, Sun=6
    if wd == 5:  # Saturday
        return False
    if wd == 4 and dt.hour >= 22:  # Friday >= 22:00 UTC
        return False
    if wd == 6 and dt.hour < 22:  # Sunday < 22:00 UTC
        return False
    return True


def filter_closed_utc_candles(
    records: list[CandleRecord],
    now_utc: datetime | None = None,
) -> tuple[list[CandleRecord], int, int]:
    """Keep strictly closed, OHLC-valid candles normalized to UTC.

    Returns: (valid_closed_records, open_candles_dropped, invalid_candles_dropped)
    """
    cutoff = ensure_utc(now_utc or datetime.now(timezone.utc))
    valid: list[CandleRecord] = []
    open_dropped = 0
    invalid_dropped = 0

    for r in records:
        open_t = ensure_utc(r.open_time)
        close_t = ensure_utc(r.close_time)

        if r.market_type not in ALLOWED_MARKET_TYPES:
            invalid_dropped += 1
            continue

        # Strictly closed candles only: close_time must be <= now_utc and > open_time.
        if close_t <= open_t:
            invalid_dropped += 1
            continue
        if close_t > cutoff:
            open_dropped += 1
            continue

        # OHLC & volume sanity checks.
        if (
            r.open <= 0
            or r.high <= 0
            or r.low <= 0
            or r.close <= 0
            or r.volume < 0
            or r.high < max(r.open, r.close)
            or r.low > min(r.open, r.close)
            or r.high < r.low
        ):
            invalid_dropped += 1
            continue

        valid.append(
            CandleRecord(
                symbol=r.symbol.upper().strip(),
                market_type=r.market_type,
                timeframe=r.timeframe.lower().strip(),
                open_time=open_t,
                close_time=close_t,
                open=float(r.open),
                high=float(r.high),
                low=float(r.low),
                close=float(r.close),
                volume=float(r.volume),
                source=r.source,
            )
        )

    return valid, open_dropped, invalid_dropped


def deduplicate_candles(records: list[CandleRecord]) -> tuple[list[CandleRecord], int]:
    """Remove duplicate candles within a batch by (symbol, market_type, timeframe, open_time)."""
    seen: set[tuple[str, str, str, datetime]] = set()
    unique: list[CandleRecord] = []
    duplicates = 0
    for r in records:
        key = (r.symbol, r.market_type, r.timeframe, r.open_time)
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        unique.append(r)
    unique.sort(key=lambda x: x.open_time)
    return unique, duplicates


def detect_candle_gaps(
    open_times: list[datetime],
    timeframe: str,
    market_type: str,
    max_gap_details: int = 100,
) -> list[dict[str, str]]:
    """Detect missing candle open_time slots between min and max timestamps in UTC.

    Crypto (usdtm_futures / spot) expects continuous 24/7 bars.
    MT5 gold (mt5_demo) excludes standard weekend closures (Fri 22:00 -> Sun 22:00 UTC).
    """
    if len(open_times) < 2:
        return []

    step = timeframe_to_timedelta(timeframe)
    normalized = sorted({ensure_utc(t) for t in open_times})
    present = set(normalized)

    gaps: list[dict[str, str]] = []
    cursor = normalized[0] + step
    end = normalized[-1]

    while cursor < end:
        if cursor not in present:
            if market_type == MARKET_TYPE_MT5_DEMO and not is_xauusd_market_open(cursor):
                cursor += step
                continue
            if len(gaps) < max_gap_details:
                gaps.append(
                    {
                        "missing_open_time": cursor.isoformat(),
                        "expected_close_time": (cursor + step).isoformat(),
                    }
                )
            else:
                gaps.append({"truncated": "true"})
                break
        cursor += step

    return gaps
