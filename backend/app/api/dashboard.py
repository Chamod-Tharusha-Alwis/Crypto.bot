"""Module 7: Dashboard overview, bot Start/Stop, Kill Switch, leverage, and model rollback API."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Alert, BotState, DataQualityLog, EquitySnapshot, ModelVersion, SystemLog, Trade
from app.observability.alerts import dispatch_alert
from app.observability.logging import record_system_log
from app.retraining.service import rollback_model
from app.risk.engine import get_or_create_bot_state, reset_kill_switch, trigger_kill_switch
from app.safety import (
    FUTURES_MAX_LEVERAGE,
    LOCKED_TRADING_MODE,
    MARKET_TYPE_FUTURES,
    MARKET_TYPE_MT5_DEMO,
    MARKET_TYPE_SPOT,
    REAL_MONEY_ENABLED,
    SafetyViolationError,
    assert_market_config,
)

DEFAULT_BOTS: tuple[tuple[str, str, int], ...] = (
    ("BTCUSDT", MARKET_TYPE_FUTURES, 2),
    ("BTCUSDT", MARKET_TYPE_SPOT, 1),
    ("XAUUSD", MARKET_TYPE_MT5_DEMO, 2),
)


class KillSwitchRequest(BaseModel):
    reason: str = Field(default="manual_dashboard_kill_switch", min_length=1, max_length=256)


class LeverageUpdateRequest(BaseModel):
    leverage: int


class RollbackRequest(BaseModel):
    target_model_id: int | None = None


def build_dashboard_router(
    db_dep,
    auth_dep=None,
) -> APIRouter:
    dependencies = [Depends(auth_dep)] if auth_dep is not None else []
    router = APIRouter(prefix="/api", tags=["dashboard"], dependencies=dependencies)

    @router.get("/dashboard/overview")
    def dashboard_overview(
        symbol: str | None = Query(default=None),
        market_type: str | None = Query(default=None),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        # Ensure default separated bots exist so dashboard is immediately actionable.
        for sym, mtype, lev in DEFAULT_BOTS:
            get_or_create_bot_state(db, sym, mtype, leverage=lev)

        bots = list(db.scalars(select(BotState).order_by(BotState.symbol, BotState.market_type)).all())
        model_map = {
            m.id: m
            for m in db.scalars(select(ModelVersion)).all()
        }

        trade_stmt = select(Trade).order_by(Trade.opened_at.desc()).limit(100)
        eq_stmt = select(EquitySnapshot).order_by(EquitySnapshot.timestamp.asc()).limit(500)
        model_stmt = select(ModelVersion).order_by(ModelVersion.created_at.desc()).limit(50)
        dq_stmt = select(DataQualityLog).order_by(DataQualityLog.checked_at.desc()).limit(30)

        if symbol:
            sym_u = symbol.upper().strip()
            trade_stmt = trade_stmt.where(Trade.symbol == sym_u)
            eq_stmt = eq_stmt.where(EquitySnapshot.symbol == sym_u)
            model_stmt = model_stmt.where(ModelVersion.symbol == sym_u)
            dq_stmt = dq_stmt.where(DataQualityLog.symbol == sym_u)
        if market_type:
            trade_stmt = trade_stmt.where(Trade.market_type == market_type)
            eq_stmt = eq_stmt.where(EquitySnapshot.market_type == market_type)
            model_stmt = model_stmt.where(ModelVersion.market_type == market_type)
            dq_stmt = dq_stmt.where(DataQualityLog.market_type == market_type)

        trades = list(db.scalars(trade_stmt).all())
        equity_snaps = list(db.scalars(eq_stmt).all())
        models = list(db.scalars(model_stmt).all())
        dq_logs = list(db.scalars(dq_stmt).all())
        alerts = list(db.scalars(select(Alert).order_by(Alert.created_at.desc()).limit(30)).all())
        sys_logs = list(
            db.scalars(select(SystemLog).order_by(SystemLog.created_at.desc()).limit(40)).all()
        )

        closed_trades = [t for t in trades if t.status == "closed" and t.pnl is not None]
        realized_pnl = sum(float(t.pnl or 0.0) for t in closed_trades)
        wins = sum(1 for t in closed_trades if (t.pnl or 0.0) > 0)
        win_rate = (wins / len(closed_trades)) if closed_trades else 0.0
        max_dd = max((float(e.drawdown_pct) for e in equity_snaps), default=0.0)
        total_fees = sum(float(t.fee or 0.0) for t in trades)
        total_funding = sum(float(t.funding_paid or 0.0) for t in trades)

        return {
            "mode": LOCKED_TRADING_MODE,
            "real_money_enabled": REAL_MONEY_ENABLED,
            "futures_max_leverage": FUTURES_MAX_LEVERAGE,
            "summary": {
                "realized_pnl": round(realized_pnl, 4),
                "open_trades": sum(1 for t in trades if t.status == "open"),
                "closed_trades": len(closed_trades),
                "win_rate": round(win_rate, 4),
                "max_drawdown_pct": round(max_dd, 6),
                "total_fees": round(total_fees, 4),
                "total_funding_paid": round(total_funding, 4),
            },
            "bots": [
                {
                    "symbol": b.symbol,
                    "market_type": b.market_type,
                    "leverage": b.leverage,
                    "margin_mode": b.margin_mode,
                    "position_mode": b.position_mode,
                    "running": b.running,
                    "kill_switch_triggered": b.kill_switch_triggered,
                    "kill_switch_reason": b.kill_switch_reason,
                    "active_model_id": b.active_model_id,
                    "active_model_tag": model_map[b.active_model_id].version_tag
                    if b.active_model_id in model_map
                    else None,
                    "day_start_equity": b.day_start_equity,
                    "updated_at": b.updated_at.isoformat() if b.updated_at else None,
                }
                for b in bots
            ],
            "trades": [
                {
                    "id": t.id,
                    "symbol": t.symbol,
                    "market_type": t.market_type,
                    "broker": t.broker,
                    "leverage": t.leverage,
                    "margin_mode": t.margin_mode,
                    "side": t.side,
                    "qty": t.qty,
                    "entry_price": t.entry_price,
                    "exit_price": t.exit_price,
                    "stop_loss": t.stop_loss,
                    "liquidation_price": t.liquidation_price,
                    "stop_order_id": t.stop_order_id,
                    "fee": t.fee,
                    "slippage": t.slippage,
                    "funding_paid": t.funding_paid,
                    "liquidated": t.liquidated,
                    "pnl": t.pnl,
                    "pnl_pct": t.pnl_pct,
                    "status": t.status,
                    "reason": t.reason,
                    "model_version_id": t.model_version_id,
                    "opened_at": t.opened_at.isoformat() if t.opened_at else None,
                    "closed_at": t.closed_at.isoformat() if t.closed_at else None,
                }
                for t in trades
            ],
            "equity_curve": [
                {
                    "symbol": e.symbol,
                    "market_type": e.market_type,
                    "timestamp": e.timestamp.isoformat(),
                    "equity": e.equity,
                    "balance": e.balance,
                    "daily_pnl": e.daily_pnl,
                    "drawdown_pct": e.drawdown_pct,
                }
                for e in equity_snaps
            ],
            "models": [
                {
                    "id": m.id,
                    "symbol": m.symbol,
                    "market_type": m.market_type,
                    "timeframe": m.timeframe,
                    "version_tag": m.version_tag,
                    "status": m.status,
                    "decision_reason": m.decision_reason,
                    "metrics": m.metrics_json,
                    "baseline_comparison": m.baseline_comparison_json,
                    "promoted_at": m.promoted_at.isoformat() if m.promoted_at else None,
                    "created_at": m.created_at.isoformat() if m.created_at else None,
                }
                for m in models
            ],
            "data_quality": [
                {
                    "id": d.id,
                    "symbol": d.symbol,
                    "market_type": d.market_type,
                    "timeframe": d.timeframe,
                    "rows_inserted": d.rows_inserted,
                    "duplicates_found": d.duplicates_found,
                    "gaps_found": d.gaps_found,
                    "checked_at": d.checked_at.isoformat() if d.checked_at else None,
                }
                for d in dq_logs
            ],
            "alerts": [
                {
                    "id": a.id,
                    "severity": a.severity,
                    "category": a.category,
                    "message": a.message,
                    "delivered": a.delivered,
                    "created_at": a.created_at.isoformat() if a.created_at else None,
                }
                for a in alerts
            ],
            "logs": [
                {
                    "id": l.id,
                    "level": l.level,
                    "module": l.module,
                    "message": l.message,
                    "created_at": l.created_at.isoformat() if l.created_at else None,
                }
                for l in sys_logs
            ],
        }

    @router.post("/bots/{symbol}/{market_type}/start")
    def start_bot(symbol: str, market_type: str, db: Session = Depends(db_dep)) -> dict[str, object]:
        try:
            state = get_or_create_bot_state(db, symbol, market_type)
        except SafetyViolationError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

        if state.kill_switch_triggered:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot start bot while kill switch is active: {state.kill_switch_reason}",
            )
        state.running = True
        state.updated_at = datetime.now(timezone.utc)
        db.commit()
        return {"symbol": state.symbol, "market_type": state.market_type, "running": True}

    @router.post("/bots/{symbol}/{market_type}/stop")
    def stop_bot(symbol: str, market_type: str, db: Session = Depends(db_dep)) -> dict[str, object]:
        try:
            state = get_or_create_bot_state(db, symbol, market_type)
        except SafetyViolationError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

        state.running = False
        state.updated_at = datetime.now(timezone.utc)
        db.commit()
        return {"symbol": state.symbol, "market_type": state.market_type, "running": False}

    @router.post("/bots/{symbol}/{market_type}/leverage")
    def update_leverage(
        symbol: str,
        market_type: str,
        body: LeverageUpdateRequest,
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        try:
            state = get_or_create_bot_state(db, symbol, market_type)
            assert_market_config(state.market_type, body.leverage, state.margin_mode, state.position_mode)
        except SafetyViolationError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

        state.leverage = body.leverage
        state.updated_at = datetime.now(timezone.utc)
        db.commit()
        return {"symbol": state.symbol, "market_type": state.market_type, "leverage": state.leverage}

    @router.post("/bots/{symbol}/{market_type}/kill-switch")
    def api_trigger_kill_switch(
        symbol: str,
        market_type: str,
        body: KillSwitchRequest,
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        try:
            state = trigger_kill_switch(db, symbol, market_type, body.reason)
        except SafetyViolationError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        record_system_log(
            db,
            "CRITICAL",
            "dashboard",
            f"Kill switch triggered for {state.symbol}/{state.market_type}: {body.reason}",
        )
        dispatch_alert(
            db,
            severity="CRITICAL",
            category="kill_switch",
            message=f"Kill switch triggered for {state.symbol}/{state.market_type}: {body.reason}",
        )
        return {
            "symbol": state.symbol,
            "market_type": state.market_type,
            "running": state.running,
            "kill_switch_triggered": state.kill_switch_triggered,
            "kill_switch_reason": state.kill_switch_reason,
        }

    @router.post("/bots/{symbol}/{market_type}/kill-switch/reset")
    def api_reset_kill_switch(
        symbol: str, market_type: str, db: Session = Depends(db_dep)
    ) -> dict[str, object]:
        try:
            state = reset_kill_switch(db, symbol, market_type)
        except SafetyViolationError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        record_system_log(
            db,
            "WARNING",
            "dashboard",
            f"Kill switch reset for {state.symbol}/{state.market_type}",
        )
        return {
            "symbol": state.symbol,
            "market_type": state.market_type,
            "running": state.running,
            "kill_switch_triggered": state.kill_switch_triggered,
        }

    @router.post("/models/{symbol}/{market_type}/rollback")
    def api_rollback_model(
        symbol: str,
        market_type: str,
        body: RollbackRequest,
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        try:
            mv = rollback_model(db, symbol, market_type, target_model_id=body.target_model_id)
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        record_system_log(
            db,
            "WARNING",
            "retraining",
            f"Model rolled back for {mv.symbol}/{mv.market_type} to {mv.version_tag}",
        )
        dispatch_alert(
            db,
            severity="WARNING",
            category="model_rollback",
            message=f"Model rolled back for {mv.symbol}/{mv.market_type} to {mv.version_tag}",
        )
        return {
            "symbol": mv.symbol,
            "market_type": mv.market_type,
            "active_model_id": mv.id,
            "version_tag": mv.version_tag,
            "status": mv.status,
        }

    return router
