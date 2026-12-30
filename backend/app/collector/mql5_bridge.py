"""FastAPI endpoint receiving closed UTC XAUUSD candles from the local MQL5 EA demo bridge."""

from __future__ import annotations

import hmac
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.collector.schemas import CandleRecord, ensure_utc, timeframe_to_timedelta
from app.collector.service import ingest_candles
from app.config import get_settings
from app.db.session import get_db
from app.safety import MARKET_TYPE_MT5_DEMO, SafetyViolationError, assert_mt5_demo_account

router = APIRouter(prefix="/api/mt5-ea", tags=["mt5-ea-bridge"])


class EACandleItem(BaseModel):
    open_time_utc: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = Field(ge=0.0)


class EACandleBatchPayload(BaseModel):
    account_trade_mode: int
    account_login: str = ""
    symbol: str = "XAUUSD"
    timeframe: str = "1h"
    candles: list[EACandleItem]


def verify_ea_bridge_token(x_mt5_bridge_token: str | None = Header(default=None)) -> None:
    """Authenticate local MQL5 EA requests using constant-time comparison; never log tokens."""
    expected = get_settings().mt5_ea_bridge_token
    if not expected or not x_mt5_bridge_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or unconfigured MT5 EA bridge token.",
        )
    if not hmac.compare_digest(x_mt5_bridge_token, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid MT5 EA bridge token.",
        )


@router.post("/candles")
def ingest_mt5_ea_candles(
    payload: EACandleBatchPayload,
    _auth: None = Depends(verify_ea_bridge_token),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Ingest closed UTC candles uploaded by the local MQL5 DemoBridgeEA (DEMO accounts ONLY)."""
    try:
        assert_mt5_demo_account(payload.account_trade_mode)
    except SafetyViolationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc

    step = timeframe_to_timedelta(payload.timeframe)
    records = [
        CandleRecord(
            symbol=payload.symbol.upper().strip(),
            market_type=MARKET_TYPE_MT5_DEMO,
            timeframe=payload.timeframe.lower().strip(),
            open_time=ensure_utc(item.open_time_utc),
            close_time=ensure_utc(item.open_time_utc) + step,
            open=item.open,
            high=item.high,
            low=item.low,
            close=item.close,
            volume=item.volume,
            source="mt5_demo_ea",
        )
        for item in payload.candles
    ]

    report = ingest_candles(
        session=db,
        records=records,
        symbol=payload.symbol,
        market_type=MARKET_TYPE_MT5_DEMO,
        timeframe=payload.timeframe,
        source="mt5_demo_ea",
        now_utc=datetime.now(timezone.utc),
    )
    return {
        "symbol": report.symbol,
        "market_type": report.market_type,
        "timeframe": report.timeframe,
        "rows_fetched": report.rows_fetched,
        "rows_closed_valid": report.rows_closed_valid,
        "open_candles_dropped": report.open_candles_dropped,
        "rows_inserted": report.rows_inserted,
        "duplicates_found": report.duplicates_found,
        "gaps_found": report.gaps_found,
    }
