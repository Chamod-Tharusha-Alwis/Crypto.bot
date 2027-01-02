"""Non-overridable risk engine enforcing 1% trade risk, pre-liquidation stop-loss,
3% UTC daily loss limit, leverage isolation, and DB-backed kill switch.

The ML model can ONLY submit an `OrderIntent(symbol, market_type, side, confidence)`.
It has zero authority over position size, leverage, stop-loss, or broker execution.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import math

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import BotState, EquitySnapshot, Trade, TradingSettings
from app.risk.trading_settings import check_symbol_and_direction_allowed, serialize_trading_settings
from app.safety import (
    ACCOUNT_ENV_DEMO,
    AGGRESSIVE_DEMO_MAX_DAILY_LOSS_PCT,
    AGGRESSIVE_DEMO_MAX_DRAWDOWN_PCT,
    AGGRESSIVE_DEMO_MAX_LEVERAGE,
    AGGRESSIVE_DEMO_MAX_LOSS_PER_TRADE_PCT,
    AGGRESSIVE_DEMO_MAX_OPEN_TRADES,
    EXECUTION_MODE_SIGNAL_ONLY,
    FUTURES_MAX_LEVERAGE,
    MARKET_TYPE_SPOT,
    MAX_DAILY_LOSS_PCT,
    MAX_DRAWDOWN_LIMIT_PCT,
    MAX_OPEN_TRADES,
    MAX_RISK_PER_TRADE_PCT,
    MAX_TOTAL_MARGIN_FRACTION,
    MAX_TOTAL_OPEN_RISK_PCT,
    SafetyViolationError,
    assert_entry_side_allowed,
    assert_market_config,
    assert_paper_demo_mode,
    assert_stop_before_liquidation,
    estimate_isolated_liquidation_price,
)

# Transaction-scoped PostgreSQL advisory lock ID serializing trade entry checks across all bots.
TRADE_ENTRY_ADVISORY_LOCK_KEY = 73910421


def acquire_trade_entry_lock(session: Session) -> None:
    """Serialize trade entry checks within the active DB transaction (prevents open-trade race conditions)."""
    try:
        bind = session.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": TRADE_ENTRY_ADVISORY_LOCK_KEY})
    except Exception:
        pass


@dataclass(frozen=True)
class OrderIntent:
    """Strictly minimal signal object emitted by an ML model — no sizing or broker access."""

    symbol: str
    market_type: str
    side: str  # "long" or "short"
    confidence: float
    model_version_id: int | None = None
    owner_bot_symbol: str | None = None
    strategy_name: str | None = None
    strategy_version: str | None = None
    timeframe: str | None = None
    entry_reason: str | None = None


@dataclass(frozen=True)
class AccountState:
    equity: float
    balance: float
    unrealized_pnl: float = 0.0
    day_start_equity: float | None = None
    has_open_position: bool = False
    open_position_side: str | None = None


@dataclass(frozen=True)
class MarketSnapshot:
    price: float
    atr_14: float | None = None
    min_qty: float = 0.0001
    qty_step: float = 0.0001
    min_notional: float = 5.0
    maintenance_margin_rate: float = 0.004


@dataclass(frozen=True)
class RiskDecision:
    approved: bool
    reason: str
    symbol: str
    market_type: str
    side: str
    qty: float = 0.0
    entry_price: float = 0.0
    stop_loss: float = 0.0
    take_profit: float | None = None
    max_hold_until: datetime | None = None
    liquidation_price: float | None = None
    leverage: int = 1
    selected_leverage: int | None = None
    coin_exchange_max_leverage: int | None = None
    leverage_reason: str | None = None
    margin_mode: str = "cash"
    risk_pct: float = MAX_RISK_PER_TRADE_PCT
    risk_amount: float = 0.0
    kill_switch_tripped: bool = False
    model_version_id: int | None = None
    strategy_name: str | None = None
    strategy_version: str | None = None
    timeframe: str | None = None
    confidence: float | None = None
    entry_reason: str | None = None
    max_leverage_limit: int = FUTURES_MAX_LEVERAGE


def _floor_to_step(value: float, step: float) -> float:
    if step <= 0:
        return value
    return math.floor((value + 1e-12) / step) * step


def get_or_create_bot_state(
    session: Session,
    symbol: str,
    market_type: str,
    leverage: int | None = None,
    leverage_mode: str | None = None,
) -> BotState:
    sym = symbol.upper().strip()
    state = session.get(BotState, (sym, market_type))
    if state is not None:
        return state

    if market_type == MARKET_TYPE_SPOT:
        eff_lev = 1
        eff_margin = "cash"
        eff_lev_mode = "manual"
    else:
        eff_lev = leverage if leverage is not None else 2
        eff_margin = "isolated"
        eff_lev_mode = leverage_mode or ("auto" if sym == "ALL_MARKET_AI" else "manual")

    assert_market_config(market_type, eff_lev, eff_margin, "one_way")
    state = BotState(
        symbol=sym,
        market_type=market_type,
        leverage=eff_lev,
        leverage_mode=eff_lev_mode,
        margin_mode=eff_margin,
        position_mode="one_way",
        running=False,
        kill_switch_triggered=False,
    )
    session.add(state)
    session.commit()
    session.refresh(state)
    return state


def trigger_kill_switch(session: Session, symbol: str, market_type: str, reason: str) -> BotState:
    state = get_or_create_bot_state(session, symbol, market_type)
    state.kill_switch_triggered = True
    state.kill_switch_reason = reason
    state.running = False
    state.updated_at = datetime.now(timezone.utc)
    session.commit()
    session.refresh(state)

    # Instant alert for EVERY kill switch trigger (manual or automatic 3% daily loss limit).
    try:
        from app.observability.alerts import dispatch_alert
        from app.observability.logging import record_system_log

        msg = f"KILL SWITCH TRIGGERED on {state.symbol}/{state.market_type}: {reason}"
        record_system_log(session, "CRITICAL", "risk_engine", msg)
        dispatch_alert(session, "CRITICAL", "kill_switch", msg)
    except Exception:
        pass
    return state


def reset_kill_switch(session: Session, symbol: str, market_type: str) -> BotState:
    state = get_or_create_bot_state(session, symbol, market_type)
    state.kill_switch_triggered = False
    state.kill_switch_reason = None
    state.updated_at = datetime.now(timezone.utc)
    session.commit()
    session.refresh(state)
    return state


class RiskEngine:
    """Hard risk boundary that the ML model cannot bypass or override."""

    def __init__(
        self,
        sl_atr_mult: float = 2.0,
        fallback_sl_pct: float = 0.02,
    ) -> None:
        # Hardcoded immutable limits — cannot be raised via constructor or model input.
        self._max_risk_per_trade_pct: float = MAX_RISK_PER_TRADE_PCT
        self._max_daily_loss_pct: float = MAX_DAILY_LOSS_PCT
        self._sl_atr_mult: float = sl_atr_mult
        self._fallback_sl_pct: float = fallback_sl_pct

    def evaluate(
        self,
        session: Session,
        intent: OrderIntent,
        account: AccountState,
        market: MarketSnapshot,
        now_utc: datetime | None = None,
        leverage_override: int | None = None,
        coin_exchange_max_leverage: int | None = None,
        leverage_reason: str | None = None,
        take_profit: float | None = None,
        max_hold_until: datetime | None = None,
        enforce_execution_mode: bool = False,
        safety_filter_decision: str = "TRADE",
    ) -> RiskDecision:
        assert_paper_demo_mode(get_settings().trading_mode)

        sym = intent.symbol.upper().strip()
        side = intent.side.lower().strip()
        now = now_utc or datetime.now(timezone.utc)
        today_str = now.strftime("%Y-%m-%d")

        # Serialize concurrent entry evaluations across all bots (eliminates max_open_trades race).
        acquire_trade_entry_lock(session)

        # Load persisted TradingSettings when present (applies to NEW trades only).
        ts_row = session.get(TradingSettings, 1)
        is_aggressive_demo = bool(
            ts_row is not None
            and getattr(ts_row, "sizing_profile", "standard") == "aggressive_demo"
            and getattr(ts_row, "aggressive_confirmed_at", None) is not None
            and intent.market_type != MARKET_TYPE_SPOT
        )
        max_lev_limit = AGGRESSIVE_DEMO_MAX_LEVERAGE if is_aggressive_demo else FUTURES_MAX_LEVERAGE

        if is_aggressive_demo:
            eff_max_open_trades = AGGRESSIVE_DEMO_MAX_OPEN_TRADES
            eff_max_risk_pct = AGGRESSIVE_DEMO_MAX_LOSS_PER_TRADE_PCT
            eff_max_open_risk_pct = AGGRESSIVE_DEMO_MAX_LOSS_PER_TRADE_PCT * AGGRESSIVE_DEMO_MAX_OPEN_TRADES
            eff_max_daily_loss_pct = AGGRESSIVE_DEMO_MAX_DAILY_LOSS_PCT
        else:
            eff_max_open_trades = (
                min(int(ts_row.max_open_trades), MAX_OPEN_TRADES)
                if ts_row is not None
                else MAX_OPEN_TRADES
            )
            eff_max_open_risk_pct = (
                min(float(ts_row.max_total_open_risk_pct), MAX_TOTAL_OPEN_RISK_PCT)
                if ts_row is not None
                else MAX_TOTAL_OPEN_RISK_PCT
            )
            eff_max_risk_pct = (
                min(float(ts_row.risk_per_trade_pct), self._max_risk_per_trade_pct)
                if ts_row is not None
                else self._max_risk_per_trade_pct
            )
            eff_max_daily_loss_pct = (
                min(float(ts_row.daily_loss_limit_pct), self._max_daily_loss_pct)
                if ts_row is not None
                else self._max_daily_loss_pct
            )
        eff_sl_atr_mult = (
            float(ts_row.sl_atr_multiplier) if ts_row is not None else self._sl_atr_mult
        )

        # Use owner_bot_symbol when provided (e.g. ALL_MARKET_AI) so scanning individual altcoins
        # NEVER creates stray per-coin rows in bot_state!
        owner_sym = (intent.owner_bot_symbol or sym).upper().strip()
        state = get_or_create_bot_state(session, owner_sym, intent.market_type)

        # Hard Signal-Only & Running enforcement for automated bot loops (A.2 guarantee).
        if enforce_execution_mode:
            if not state.running:
                return RiskDecision(
                    approved=False,
                    reason="blocked_bot_stopped",
                    symbol=sym,
                    market_type=state.market_type,
                    side=side,
                    leverage=state.leverage,
                    margin_mode=state.margin_mode,
                    model_version_id=intent.model_version_id,
                )
            if state.execution_mode == EXECUTION_MODE_SIGNAL_ONLY:
                return RiskDecision(
                    approved=False,
                    reason="blocked_signal_only_mode",
                    symbol=sym,
                    market_type=state.market_type,
                    side=side,
                    leverage=state.leverage,
                    margin_mode=state.margin_mode,
                    model_version_id=intent.model_version_id,
                )

        eff_leverage = (
            int(leverage_override)
            if (leverage_override is not None and state.market_type != MARKET_TYPE_SPOT)
            else state.leverage
        )

        # Cross-bot global open trades, total open risk (<=3%), and total margin cap enforcement
        open_demo_trades = list(
            session.scalars(
                select(Trade).where(
                    Trade.account_env == ACCOUNT_ENV_DEMO,
                    Trade.status == "open",
                )
            ).all()
        )
        if len(open_demo_trades) >= eff_max_open_trades:
            return RiskDecision(
                approved=False,
                reason=f"max_open_trades_reached ({len(open_demo_trades)}/{eff_max_open_trades})",
                symbol=sym,
                market_type=state.market_type,
                side=side,
                leverage=eff_leverage,
                selected_leverage=eff_leverage,
                coin_exchange_max_leverage=coin_exchange_max_leverage,
                leverage_reason=leverage_reason,
                margin_mode=state.margin_mode,
                model_version_id=intent.model_version_id,
            )
        used_open_risk_pct = sum(float(t.risk_pct or 0.0) for t in open_demo_trades)
        remaining_open_risk_pct = eff_max_open_risk_pct - used_open_risk_pct
        if remaining_open_risk_pct <= 1e-6:
            return RiskDecision(
                approved=False,
                reason=f"total_open_risk_cap_reached ({used_open_risk_pct:.2%}/{eff_max_open_risk_pct:.2%})",
                symbol=sym,
                market_type=state.market_type,
                side=side,
                leverage=eff_leverage,
                selected_leverage=eff_leverage,
                coin_exchange_max_leverage=coin_exchange_max_leverage,
                leverage_reason=leverage_reason,
                margin_mode=state.margin_mode,
                model_version_id=intent.model_version_id,
            )
        # Never exceed remaining open risk budget; when trading up to 10 slots, respect the same 3% cap
        eff_max_risk_pct = min(eff_max_risk_pct, remaining_open_risk_pct)

        # 1. Enforce market/leverage/margin/position-mode/side locks + user direction/coin filters.
        try:
            assert_market_config(
                state.market_type,
                eff_leverage,
                state.margin_mode,
                state.position_mode,
                max_leverage_limit=max_lev_limit,
            )
            assert_entry_side_allowed(state.market_type, side)
        except SafetyViolationError as exc:
            return RiskDecision(
                approved=False,
                reason=f"safety_violation: {exc}",
                symbol=sym,
                market_type=state.market_type,
                side=side,
                leverage=eff_leverage,
                selected_leverage=eff_leverage,
                coin_exchange_max_leverage=coin_exchange_max_leverage,
                leverage_reason=leverage_reason,
                margin_mode=state.margin_mode,
                model_version_id=intent.model_version_id,
            )

        if ts_row is not None:
            allowed_ok, filter_reason = check_symbol_and_direction_allowed(
                serialize_trading_settings(ts_row), sym, side
            )
            if not allowed_ok:
                return RiskDecision(
                    approved=False,
                    reason=f"trading_settings_filter: {filter_reason}",
                    symbol=sym,
                    market_type=state.market_type,
                    side=side,
                    leverage=eff_leverage,
                    selected_leverage=eff_leverage,
                    coin_exchange_max_leverage=coin_exchange_max_leverage,
                    leverage_reason=leverage_reason,
                    margin_mode=state.margin_mode,
                    model_version_id=intent.model_version_id,
                )

        # 2. Persistent kill switch check.
        if state.kill_switch_triggered:
            return RiskDecision(
                approved=False,
                reason=f"kill_switch_active: {state.kill_switch_reason or 'triggered'}",
                symbol=sym,
                market_type=state.market_type,
                side=side,
                leverage=state.leverage,
                margin_mode=state.margin_mode,
                kill_switch_tripped=True,
                model_version_id=intent.model_version_id,
            )

        if account.equity <= 0 or market.price <= 0:
            return RiskDecision(
                approved=False,
                reason="invalid_equity_or_price",
                symbol=sym,
                market_type=state.market_type,
                side=side,
                leverage=state.leverage,
                margin_mode=state.margin_mode,
                model_version_id=intent.model_version_id,
            )

        # 3. Track UTC day-start equity & enforce 3% daily loss limit (trips persistent kill switch).
        if state.day_start_date != today_str or state.day_start_equity is None:
            state.day_start_date = today_str
            state.day_start_equity = (
                account.day_start_equity
                if account.day_start_equity is not None
                else account.equity
            )
            session.commit()

        day_ref = (
            account.day_start_equity
            if account.day_start_equity is not None
            else state.day_start_equity
        )
        assert day_ref is not None and day_ref > 0
        daily_return = (account.equity - day_ref) / day_ref
        if daily_return <= -eff_max_daily_loss_pct:
            reason = (
                f"daily_loss_limit_breached: daily_return={daily_return:.4%} "
                f"<= -{eff_max_daily_loss_pct:.2%}"
            )
            trigger_kill_switch(session, sym, state.market_type, reason)
            from app.observability.alerts import dispatch_alert

            dispatch_alert(
                session,
                "CRITICAL",
                "daily_loss_limit",
                f"{sym}/{state.market_type} {reason}",
            )
            return RiskDecision(
                approved=False,
                reason=reason,
                symbol=sym,
                market_type=state.market_type,
                side=side,
                leverage=state.leverage,
                margin_mode=state.margin_mode,
                kill_switch_tripped=True,
                model_version_id=intent.model_version_id,
            )

        # 3b. Hard Peak-to-Trough Max Drawdown Lock (cannot be overridden by model or strategy!)
        eff_max_dd_pct = AGGRESSIVE_DEMO_MAX_DRAWDOWN_PCT if is_aggressive_demo else MAX_DRAWDOWN_LIMIT_PCT
        peak_row = session.scalar(
            select(EquitySnapshot)
            .where(
                EquitySnapshot.account_env == ACCOUNT_ENV_DEMO,
                EquitySnapshot.market_type == state.market_type,
            )
            .order_by(EquitySnapshot.peak_equity.desc())
            .limit(1)
        )
        peak_eq = max(float(peak_row.peak_equity) if peak_row is not None else 0.0, float(day_ref))
        if peak_eq > 0:
            curr_dd = (peak_eq - account.equity) / peak_eq
            if curr_dd >= eff_max_dd_pct:
                dd_reason = (
                    f"max_drawdown_limit_breached: drawdown={curr_dd:.4%} "
                    f">= {eff_max_dd_pct:.2%} (peak=${peak_eq:,.2f}, equity=${account.equity:,.2f})"
                )
                trigger_kill_switch(session, sym, state.market_type, dd_reason)
                from app.observability.alerts import dispatch_alert

                dispatch_alert(
                    session,
                    "CRITICAL",
                    "max_drawdown_limit",
                    f"{sym}/{state.market_type} {dd_reason}",
                )
                return RiskDecision(
                    approved=False,
                    reason=dd_reason,
                    symbol=sym,
                    market_type=state.market_type,
                    side=side,
                    leverage=state.leverage,
                    margin_mode=state.margin_mode,
                    kill_switch_tripped=True,
                    model_version_id=intent.model_version_id,
                )

        # 4. One-way mode: prevent duplicate pyramiding in same direction.
        if account.has_open_position and account.open_position_side == side:
            return RiskDecision(
                approved=False,
                reason="position_already_open_same_side",
                symbol=sym,
                market_type=state.market_type,
                side=side,
                leverage=state.leverage,
                margin_mode=state.margin_mode,
                model_version_id=intent.model_version_id,
            )

        # 5. Mandatory stop-loss placed strictly well before isolated liquidation price.
        if market.atr_14 is not None and math.isfinite(market.atr_14) and market.atr_14 > 0:
            sl_dist = market.atr_14 * eff_sl_atr_mult
        else:
            sl_dist = market.price * self._fallback_sl_pct

        liq_price: float | None = None
        if state.market_type != MARKET_TYPE_SPOT:
            liq_price = estimate_isolated_liquidation_price(
                side=side,
                entry_price=market.price,
                leverage=eff_leverage,
                maintenance_margin_rate=market.maintenance_margin_rate,
                max_leverage_limit=max_lev_limit,
            )
            # Clamp stop distance to at most 45% of distance to liquidation (well before liq).
            max_safe_sl_dist = abs(market.price - liq_price) * 0.45
            sl_dist = min(sl_dist, max_safe_sl_dist)

        stop_loss = (market.price - sl_dist) if side == "long" else (market.price + sl_dist)
        if state.market_type != MARKET_TYPE_SPOT:
            assert_stop_before_liquidation(
                side=side,
                entry_price=market.price,
                stop_loss=stop_loss,
                leverage=eff_leverage,
                maintenance_margin_rate=market.maintenance_margin_rate,
                max_leverage_limit=max_lev_limit,
            )
        elif stop_loss <= 0 or stop_loss >= market.price:
            return RiskDecision(
                approved=False,
                reason="invalid_spot_stop_loss",
                symbol=sym,
                market_type=state.market_type,
                side=side,
                leverage=eff_leverage,
                margin_mode=state.margin_mode,
                model_version_id=intent.model_version_id,
            )

        # 6. Sizing: Aggressive Demo profile (15% margin, <=5% SL loss, limits beat tiers) OR Standard <=1% risk!
        if is_aggressive_demo:
            from app.risk.aggressive_profile import compute_aggressive_demo_sizing

            agg = compute_aggressive_demo_sizing(
                symbol=sym,
                side=side,
                entry_price=market.price,
                stop_loss=stop_loss,
                wallet_usdt=account.equity,
                coin_exchange_max_leverage=coin_exchange_max_leverage or max_lev_limit,
                mmr=market.maintenance_margin_rate,
                safety_filter_decision=safety_filter_decision,
            )
            eff_leverage = agg.selected_leverage
            liq_price = agg.liquidation_price
            leverage_reason = agg.reason
            max_risk_dollars = agg.max_loss_cap_usdt
            qty = _floor_to_step(agg.qty, market.qty_step)
        else:
            max_risk_dollars = account.equity * eff_max_risk_pct
            raw_qty_by_risk = max_risk_dollars / abs(market.price - stop_loss)

            # Buying power cap: never exceed equity * eff_leverage * 0.98.
            max_notional = account.equity * eff_leverage * 0.98
            qty = _floor_to_step(min(raw_qty_by_risk, max_notional / market.price), market.qty_step)

        if qty < market.min_qty or (qty * market.price) < market.min_notional:
            return RiskDecision(
                approved=False,
                reason="order_below_exchange_minimums",
                symbol=sym,
                market_type=state.market_type,
                side=side,
                leverage=eff_leverage,
                margin_mode=state.margin_mode,
                model_version_id=intent.model_version_id,
            )

        actual_risk = qty * abs(market.price - stop_loss)
        if actual_risk > max_risk_dollars + 1e-9:
            raise SafetyViolationError(
                f"Calculated trade risk {actual_risk:.4f} exceeded {eff_max_risk_pct:.2%} cap {max_risk_dollars:.4f}."
            )

        return RiskDecision(
            approved=True,
            reason="approved",
            symbol=sym,
            market_type=state.market_type,
            side=side,
            qty=qty,
            entry_price=market.price,
            stop_loss=stop_loss,
            take_profit=take_profit,
            max_hold_until=max_hold_until,
            liquidation_price=liq_price,
            leverage=eff_leverage,
            selected_leverage=eff_leverage,
            coin_exchange_max_leverage=coin_exchange_max_leverage,
            leverage_reason=leverage_reason,
            margin_mode=state.margin_mode,
            risk_pct=round(actual_risk / account.equity, 6) if account.equity > 0 else eff_max_risk_pct,
            risk_amount=actual_risk,
            kill_switch_tripped=False,
            model_version_id=intent.model_version_id,
            strategy_name=intent.strategy_name,
            strategy_version=intent.strategy_version,
            timeframe=intent.timeframe,
            confidence=intent.confidence,
            entry_reason=intent.entry_reason,
            max_leverage_limit=max_lev_limit,
        )
