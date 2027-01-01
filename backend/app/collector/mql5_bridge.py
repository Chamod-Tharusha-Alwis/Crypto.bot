"""FastAPI endpoints for the local MQL5 EA demo bridge (XAUUSD closed UTC candles + demo orders)."""

from __future__ import annotations

from collections import defaultdict, deque
import hmac
from datetime import datetime, timezone
import threading
import time

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.collector.schemas import CandleRecord, ensure_utc, timeframe_to_timedelta
from app.collector.service import ingest_candles
from app.config import get_settings
from app.db.session import get_db
from app.execution.mt5_ea_executor import (
    fetch_pending_mt5_commands,
    record_mt5_command_result,
)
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


class EACommandResultPayload(BaseModel):
    account_trade_mode: int
    status: str = Field(pattern="^(filled|failed|closed_fail_safe)$")
    broker_ticket: str | None = None
    filled_price: float | None = None
    stop_order_confirmed: bool = False
    error_message: str | None = None


_ea_failures: dict[str, deque[float]] = defaultdict(deque)
_ea_rate_lock = threading.Lock()
_EA_MAX_FAILURES = 5
_EA_WINDOW_SECONDS = 60.0


def reset_ea_bridge_rate_limiter() -> None:
    with _ea_rate_lock:
        _ea_failures.clear()


def verify_ea_bridge_token(
    request: Request,
    x_mt5_bridge_token: str | None = Header(default=None),
) -> None:
    """Authenticate local MQL5 EA requests using constant-time comparison + brute-force throttling."""
    peer = request.client.host if (request.client and request.client.host) else "unknown"
    now_m = time.monotonic()
    cutoff = now_m - _EA_WINDOW_SECONDS
    with _ea_rate_lock:
        bucket = _ea_failures[peer]
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= _EA_MAX_FAILURES:
            retry_after = max(1, int(_EA_WINDOW_SECONDS - (now_m - bucket[0])) + 1)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many invalid MT5 EA bridge auth attempts. Retry in {retry_after}s.",
                headers={"Retry-After": str(retry_after)},
            )

    expected = get_settings().mt5_ea_bridge_token
    if not expected or not x_mt5_bridge_token or not hmac.compare_digest(x_mt5_bridge_token, expected):
        with _ea_rate_lock:
            _ea_failures[peer].append(now_m)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing MT5 EA bridge token.",
        )
    with _ea_rate_lock:
        _ea_failures.pop(peer, None)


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


@router.get("/commands/pending")
def get_pending_ea_commands(
    account_trade_mode: int = Query(...),
    symbol: str | None = Query(default=None),
    _auth: None = Depends(verify_ea_bridge_token),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Poll queued demo trade commands for the local MQL5 EA (DEMO accounts ONLY)."""
    try:
        cmds = fetch_pending_mt5_commands(
            session=db, account_trade_mode=account_trade_mode, symbol=symbol
        )
    except SafetyViolationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc

    return {
        "commands": [
            {
                "id": c.id,
                "symbol": c.symbol,
                "action": c.action,
                "qty": c.qty,
                "stop_loss": c.stop_loss,
                "leverage": c.leverage,
            }
            for c in cmds
        ]
    }


@router.post("/commands/{cmd_id}/result")
def post_ea_command_result(
    cmd_id: int,
    payload: EACommandResultPayload,
    _auth: None = Depends(verify_ea_bridge_token),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Report execution/stop-loss/fail-close status from the local MQL5 DemoBridgeEA."""
    try:
        cmd = record_mt5_command_result(
            session=db,
            cmd_id=cmd_id,
            account_trade_mode=payload.account_trade_mode,
            status=payload.status,
            broker_ticket=payload.broker_ticket,
            filled_price=payload.filled_price,
            stop_order_confirmed=payload.stop_order_confirmed,
            error_message=payload.error_message,
        )
    except SafetyViolationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return {
        "id": cmd.id,
        "status": cmd.status,
        "broker_ticket": cmd.broker_ticket,
        "stop_order_confirmed": cmd.stop_order_confirmed,
    }
