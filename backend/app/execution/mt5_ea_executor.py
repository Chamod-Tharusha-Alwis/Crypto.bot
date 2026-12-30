"""Local MQL5 EA demo-only execution queue and result handler for XAUUSD."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import Mt5EaCommand, Trade
from app.risk.engine import RiskDecision
from app.safety import (
    MARKET_TYPE_MT5_DEMO,
    SafetyViolationError,
    assert_entry_side_allowed,
    assert_market_config,
    assert_mt5_demo_account,
    assert_paper_demo_mode,
    assert_stop_before_liquidation,
)


def enqueue_mt5_demo_order(session: Session, decision: RiskDecision) -> tuple[Trade, Mt5EaCommand]:
    """Create a pending XAUUSD demo trade + command for the local MQL5 DemoBridgeEA."""
    assert_paper_demo_mode(get_settings().trading_mode)
    if not decision.approved:
        raise SafetyViolationError(f"Refusing to enqueue unapproved decision: {decision.reason}")
    if decision.market_type != MARKET_TYPE_MT5_DEMO:
        raise SafetyViolationError(
            f"MT5 EA executor only accepts mt5_demo; got {decision.market_type!r}"
        )

    assert_market_config(decision.market_type, decision.leverage, decision.margin_mode, "one_way")
    assert_entry_side_allowed(decision.market_type, decision.side)
    liq_price = assert_stop_before_liquidation(
        decision.side, decision.entry_price, decision.stop_loss, decision.leverage
    )

    trade = Trade(
        symbol=decision.symbol,
        broker="mt5_demo_ea",
        market_type=MARKET_TYPE_MT5_DEMO,
        leverage=decision.leverage,
        margin_mode=decision.margin_mode,
        side=decision.side,
        qty=decision.qty,
        entry_price=decision.entry_price,
        stop_loss=decision.stop_loss,
        liquidation_price=liq_price,
        status="pending_ea",
        reason="queued_for_mql5_demo_ea",
        model_version_id=decision.model_version_id,
    )
    session.add(trade)
    session.flush()

    cmd = Mt5EaCommand(
        symbol=decision.symbol,
        action="open_long" if decision.side == "long" else "open_short",
        qty=decision.qty,
        stop_loss=decision.stop_loss,
        leverage=decision.leverage,
        status="pending",
        trade_id=trade.id,
    )
    session.add(cmd)
    session.commit()
    session.refresh(trade)
    session.refresh(cmd)
    return trade, cmd


def fetch_pending_mt5_commands(
    session: Session,
    account_trade_mode: int,
    symbol: str | None = None,
) -> list[Mt5EaCommand]:
    """Return pending commands ONLY after verifying the MQL5 EA is on a DEMO account."""
    assert_mt5_demo_account(account_trade_mode)
    stmt = (
        select(Mt5EaCommand)
        .where(Mt5EaCommand.status == "pending")
        .order_by(Mt5EaCommand.created_at.asc())
    )
    if symbol:
        stmt = stmt.where(Mt5EaCommand.symbol == symbol.upper().strip())
    return list(session.scalars(stmt).all())


def record_mt5_command_result(
    session: Session,
    cmd_id: int,
    account_trade_mode: int,
    status: str,
    broker_ticket: str | None = None,
    filled_price: float | None = None,
    stop_order_confirmed: bool = False,
    error_message: str | None = None,
) -> Mt5EaCommand:
    """Record MQL5 EA execution result; fail-close if stop-loss was not confirmed."""
    assert_mt5_demo_account(account_trade_mode)
    cmd = session.get(Mt5EaCommand, cmd_id)
    if cmd is None:
        raise ValueError(f"Unknown MT5 EA command id={cmd_id}")

    now = datetime.now(timezone.utc)
    cmd.status = status
    cmd.broker_ticket = broker_ticket
    cmd.filled_price = filled_price
    cmd.stop_order_confirmed = stop_order_confirmed
    cmd.error_message = error_message
    cmd.updated_at = now

    if cmd.trade_id is not None:
        trade = session.get(Trade, cmd.trade_id)
        if trade is not None:
            trade.broker_order_id = broker_ticket
            if filled_price is not None and filled_price > 0:
                trade.entry_price = filled_price
            if status == "filled" and stop_order_confirmed:
                trade.status = "open"
                trade.stop_order_id = f"mt5_sl_{broker_ticket or cmd.id}"
                trade.reason = "mt5_demo_ea_filled_with_sl"
            elif status == "closed_fail_safe":
                trade.status = "closed"
                trade.exit_price = filled_price or trade.entry_price
                trade.reason = "fail_close_mt5_sl_not_confirmed"
                trade.closed_at = now
            else:
                trade.status = "rejected"
                trade.reason = error_message or f"mt5_ea_{status}"
                trade.closed_at = now

    session.commit()
    session.refresh(cmd)
    return cmd
