"""Database ingestion, quality logging, and UTC DataFrame loaders for Module 1."""

from __future__ import annotations

from datetime import datetime, timezone

import pandas as pd
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.collector.quality import (
    deduplicate_candles,
    detect_candle_gaps,
    filter_closed_utc_candles,
)
from app.collector.schemas import CandleRecord, FundingRateRecord, IngestionReport, ensure_utc
from app.db.models import Candle, DataQualityLog, FundingRate


def _dialect_insert(session: Session, model: type):
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        return pg_insert(model)
    if dialect == "sqlite":
        return sqlite_insert(model)
    raise RuntimeError(f"Unsupported SQL dialect for upsert: {dialect}")


def ingest_candles(
    session: Session,
    records: list[CandleRecord],
    symbol: str,
    market_type: str,
    timeframe: str,
    source: str,
    now_utc: datetime | None = None,
) -> IngestionReport:
    """Validate closed UTC candles, check duplicates and gaps, upsert idempotently, and log quality."""
    rows_fetched = len(records)
    valid_closed, open_dropped, invalid_dropped = filter_closed_utc_candles(
        records, now_utc=now_utc
    )
    unique_records, batch_dups = deduplicate_candles(valid_closed)

    existing_dups = 0
    rows_inserted = 0

    if unique_records:
        open_times = [r.open_time for r in unique_records]
        existing_stmt = select(Candle.open_time).where(
            Candle.symbol == symbol.upper(),
            Candle.market_type == market_type,
            Candle.timeframe == timeframe.lower(),
            Candle.open_time.in_(open_times),
        )
        existing_times = {ensure_utc(t) for t in session.scalars(existing_stmt).all()}
        existing_dups = sum(1 for r in unique_records if r.open_time in existing_times)
        rows_inserted = len(unique_records) - existing_dups

        now_ts = ensure_utc(now_utc or datetime.now(timezone.utc))
        payload = [
            {
                "symbol": r.symbol,
                "market_type": r.market_type,
                "timeframe": r.timeframe,
                "open_time": r.open_time,
                "close_time": r.close_time,
                "open": r.open,
                "high": r.high,
                "low": r.low,
                "close": r.close,
                "volume": r.volume,
                "source": r.source,
                "ingested_at": now_ts,
            }
            for r in unique_records
        ]
        stmt = _dialect_insert(session, Candle).values(payload).on_conflict_do_nothing(
            index_elements=["symbol", "market_type", "timeframe", "open_time"]
        )
        session.execute(stmt)

    # Check gaps over the stored continuous series for this (symbol, market_type, timeframe).
    all_open_times_stmt = (
        select(Candle.open_time)
        .where(
            Candle.symbol == symbol.upper(),
            Candle.market_type == market_type,
            Candle.timeframe == timeframe.lower(),
        )
        .order_by(Candle.open_time.asc())
    )
    all_open_times = [ensure_utc(t) for t in session.scalars(all_open_times_stmt).all()]
    gaps = detect_candle_gaps(all_open_times, timeframe=timeframe, market_type=market_type)

    total_dups = batch_dups + existing_dups
    dq_log = DataQualityLog(
        symbol=symbol.upper(),
        market_type=market_type,
        timeframe=timeframe.lower(),
        source=source,
        rows_fetched=rows_fetched,
        rows_inserted=rows_inserted,
        duplicates_found=total_dups,
        gaps_found=len(gaps),
        gap_details_json=gaps if gaps else None,
        checked_at=ensure_utc(now_utc or datetime.now(timezone.utc)),
    )
    session.add(dq_log)
    session.commit()

    return IngestionReport(
        symbol=symbol.upper(),
        market_type=market_type,
        timeframe=timeframe.lower(),
        source=source,
        rows_fetched=rows_fetched,
        rows_closed_valid=len(valid_closed),
        open_candles_dropped=open_dropped,
        invalid_candles_dropped=invalid_dropped,
        rows_inserted=rows_inserted,
        duplicates_found=total_dups,
        gaps_found=len(gaps),
        gap_details=gaps,
    )


def ingest_funding_rates(
    session: Session,
    records: list[FundingRateRecord],
    symbol: str,
    now_utc: datetime | None = None,
) -> dict[str, int]:
    """Deduplicate and idempotently insert USDT-M perpetual funding rates into PostgreSQL."""
    seen: set[tuple[str, datetime]] = set()
    unique: list[FundingRateRecord] = []
    batch_dups = 0
    for r in records:
        ft = ensure_utc(r.funding_time)
        key = (r.symbol.upper(), ft)
        if key in seen:
            batch_dups += 1
            continue
        seen.add(key)
        unique.append(
            FundingRateRecord(
                symbol=r.symbol.upper(),
                funding_time=ft,
                funding_rate=float(r.funding_rate),
                mark_price=float(r.mark_price) if r.mark_price is not None else None,
                source=r.source,
            )
        )

    existing_dups = 0
    rows_inserted = 0
    if unique:
        times = [r.funding_time for r in unique]
        existing_stmt = select(FundingRate.funding_time).where(
            FundingRate.symbol == symbol.upper(),
            FundingRate.funding_time.in_(times),
        )
        existing_times = {ensure_utc(t) for t in session.scalars(existing_stmt).all()}
        existing_dups = sum(1 for r in unique if r.funding_time in existing_times)
        rows_inserted = len(unique) - existing_dups

        now_ts = ensure_utc(now_utc or datetime.now(timezone.utc))
        payload = [
            {
                "symbol": r.symbol,
                "funding_time": r.funding_time,
                "funding_rate": r.funding_rate,
                "mark_price": r.mark_price,
                "source": r.source,
                "ingested_at": now_ts,
            }
            for r in unique
        ]
        stmt = _dialect_insert(session, FundingRate).values(payload).on_conflict_do_nothing(
            index_elements=["symbol", "funding_time"]
        )
        session.execute(stmt)
        session.commit()

    return {
        "rows_fetched": len(records),
        "rows_inserted": rows_inserted,
        "duplicates_found": batch_dups + existing_dups,
    }


def load_candles_df(
    session: Session,
    symbol: str,
    market_type: str,
    timeframe: str,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
) -> pd.DataFrame:
    """Load strictly separated UTC candles for (symbol, market_type, timeframe) sorted ascending."""
    stmt = (
        select(Candle)
        .where(
            Candle.symbol == symbol.upper(),
            Candle.market_type == market_type,
            Candle.timeframe == timeframe.lower(),
        )
        .order_by(Candle.open_time.asc())
    )
    if start_time is not None:
        stmt = stmt.where(Candle.open_time >= ensure_utc(start_time))
    if end_time is not None:
        stmt = stmt.where(Candle.open_time <= ensure_utc(end_time))

    rows = session.scalars(stmt).all()
    if not rows:
        return pd.DataFrame(
            columns=["open_time", "close_time", "open", "high", "low", "close", "volume"]
        )

    df = pd.DataFrame(
        [
            {
                "open_time": ensure_utc(r.open_time),
                "close_time": ensure_utc(r.close_time),
                "open": r.open,
                "high": r.high,
                "low": r.low,
                "close": r.close,
                "volume": r.volume,
            }
            for r in rows
        ]
    )
    df["open_time"] = pd.to_datetime(df["open_time"], utc=True)
    df["close_time"] = pd.to_datetime(df["close_time"], utc=True)
    return df.sort_values("open_time").reset_index(drop=True)


def load_funding_rates_df(
    session: Session,
    symbol: str,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
) -> pd.DataFrame:
    """Load sorted UTC funding rates for a perpetual symbol."""
    stmt = (
        select(FundingRate)
        .where(FundingRate.symbol == symbol.upper())
        .order_by(FundingRate.funding_time.asc())
    )
    if start_time is not None:
        stmt = stmt.where(FundingRate.funding_time >= ensure_utc(start_time))
    if end_time is not None:
        stmt = stmt.where(FundingRate.funding_time <= ensure_utc(end_time))

    rows = session.scalars(stmt).all()
    if not rows:
        return pd.DataFrame(columns=["funding_time", "funding_rate", "mark_price"])

    df = pd.DataFrame(
        [
            {
                "funding_time": ensure_utc(r.funding_time),
                "funding_rate": r.funding_rate,
                "mark_price": r.mark_price,
            }
            for r in rows
        ]
    )
    df["funding_time"] = pd.to_datetime(df["funding_time"], utc=True)
    return df.sort_values("funding_time").reset_index(drop=True)
