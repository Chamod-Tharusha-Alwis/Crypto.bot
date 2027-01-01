"""AegisQuant v1.0 Real Account Gate & Isolated Real Futures Executor (OFF by default).

This is the ONLY controlled path beyond the demo-only lock, and it remains strictly OFF
unless ALL 6 mandatory safety gates pass simultaneously:
1. Env opt-in (`REAL_ACCOUNT_ENABLED=true`) + dedicated `BINANCE_REAL_API_KEY` / `SECRET`
   strictly separate from demo keys.
2. API key permission check via `/sapi/v1/account/apiRestrictions` — REFUSES any key with
   `enableWithdrawals=True` or `enableInternalTransfer=True` (or unverifiable restrictions).
3. An active model with `approved_for_auto=True`.
4. >= 90 days (3 months) of profitable DEMO closed-trade history after all costs (fees,
   slippage, funding).
5. Explicit operator confirmation (`ENABLE REAL ACCOUNT MAX 100 USD`).
6. Dedicated Real Account kill switch NOT triggered.

Hard real-account caps (enforced in Python + PostgreSQL CHECK constraints):
- Capital cap: $100 USDT
- Max leverage: 20x (isolated margin, one-way mode)
- Risk per trade: <= 1% ($1.00)
- Daily loss limit: <= 3% ($3.00 -> trips persistent real kill switch)
- Max open trades: 2 (account_env='real' strictly separated from demo records)
- Mandatory exchange stop-loss with immediate fail-close on failure
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable

import ccxt
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import ModelVersion, RealAccountState, Trade
from app.execution.binance_demo import StopLossPlacementFailedError, _ccxt_symbol
from app.observability.alerts import dispatch_alert
from app.observability.logging import record_system_log, redact_text
from app.risk.engine import RiskDecision
from app.scanner.all_coin import (
    ALL_MARKET_AI_SYMBOL,
    ALL_MARKET_AI_TIMEFRAME,
    is_model_valid_for_active,
)
from app.safety import (
    ACCOUNT_ENV_DEMO,
    ACCOUNT_ENV_REAL,
    MARKET_TYPE_FUTURES,
    REAL_ACCOUNT_CONFIRM_PHRASE,
    REAL_ACCOUNT_MAX_CAPITAL_USDT,
    REAL_ACCOUNT_MAX_DAILY_LOSS_PCT,
    REAL_ACCOUNT_MAX_LEVERAGE,
    REAL_ACCOUNT_MAX_OPEN_TRADES,
    REAL_ACCOUNT_MAX_RISK_PER_TRADE_PCT,
    REAL_ACCOUNT_MIN_DEMO_DAYS,
    SafetyViolationError,
    assert_binance_real_url,
    assert_market_config,
    assert_no_withdrawal_permission,
    assert_separate_real_keys,
    assert_stop_before_liquidation,
)


def get_or_create_real_account_state(session: Session) -> RealAccountState:
    row = session.get(RealAccountState, 1)
    if row is not None:
        return row
    row = RealAccountState(
        id=1,
        enabled=False,
        operator_confirmed=False,
        capital_cap_usdt=REAL_ACCOUNT_MAX_CAPITAL_USDT,
        max_leverage=REAL_ACCOUNT_MAX_LEVERAGE,
        max_risk_per_trade_pct=REAL_ACCOUNT_MAX_RISK_PER_TRADE_PCT,
        max_daily_loss_pct=REAL_ACCOUNT_MAX_DAILY_LOSS_PCT,
        max_open_trades=REAL_ACCOUNT_MAX_OPEN_TRADES,
        kill_switch_triggered=False,
        updated_at=datetime.now(timezone.utc),
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def compute_demo_track_record(session: Session, min_trades: int = 20) -> dict[str, Any]:
    """Audit closed DEMO trades (account_env='demo') for >= 90 days profitable net PnL after costs."""
    demo_closed = list(
        session.scalars(
            select(Trade)
            .where(
                Trade.account_env == ACCOUNT_ENV_DEMO,
                Trade.status == "closed",
                Trade.closed_at.is_not(None),
            )
            .order_by(Trade.opened_at.asc())
        ).all()
    )
    if not demo_closed:
        return {
            "passed": False,
            "demo_days_span": 0.0,
            "required_days": REAL_ACCOUNT_MIN_DEMO_DAYS,
            "closed_trades_count": 0,
            "required_min_trades": min_trades,
            "net_pnl_after_costs": 0.0,
            "reason": "No closed demo trades recorded yet (need >= 90 days profitable demo history).",
        }

    first_open = min(t.opened_at for t in demo_closed)
    last_close = max(t.closed_at for t in demo_closed if t.closed_at is not None)
    span_days = max(0.0, (last_close - first_open).total_seconds() / 86400.0)
    # Trade.pnl already accounts for fees, slippage, and funding paid.
    net_pnl = sum(float(t.pnl or 0.0) for t in demo_closed)

    reasons: list[str] = []
    if span_days < REAL_ACCOUNT_MIN_DEMO_DAYS:
        reasons.append(f"Demo history span is {span_days:.1f}d < required {REAL_ACCOUNT_MIN_DEMO_DAYS}d (3 months).")
    if len(demo_closed) < min_trades:
        reasons.append(f"Closed demo trades={len(demo_closed)} < required minimum {min_trades}.")
    if net_pnl <= 0.0:
        reasons.append(f"Net demo PnL after all costs is ${net_pnl:.2f} (must be strictly > $0).")

    return {
        "passed": len(reasons) == 0,
        "demo_days_span": round(span_days, 2),
        "required_days": REAL_ACCOUNT_MIN_DEMO_DAYS,
        "closed_trades_count": len(demo_closed),
        "required_min_trades": min_trades,
        "net_pnl_after_costs": round(net_pnl, 4),
        "reason": "Passed >= 90-day profitable demo track record." if not reasons else "; ".join(reasons),
    }


def fetch_real_api_restrictions(
    api_key: str,
    api_secret: str,
    restrictions_fetcher: Callable[[str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Query Binance /sapi/v1/account/apiRestrictions to verify withdrawals are disabled."""
    if restrictions_fetcher is not None:
        return restrictions_fetcher(api_key, api_secret)

    client = ccxt.binance(
        {
            "apiKey": api_key,
            "secret": api_secret,
            "enableRateLimit": True,
        }
    )
    # Verify official Binance SAPI endpoint strictly over HTTPS.
    sapi_url = str((client.urls.get("api") or {}).get("sapi", "https://api.binance.com/sapi/v1"))
    assert_binance_real_url(sapi_url)
    return dict(client.sapi_get_account_apirestrictions())


def evaluate_real_account_eligibility(
    session: Session,
    restrictions_fetcher: Callable[[str, str], dict[str, Any]] | None = None,
    check_live_key_permissions: bool = False,
) -> dict[str, Any]:
    """Evaluate all 6 mandatory Real Account unlock gates without enabling anything."""
    settings = get_settings()
    state = get_or_create_real_account_state(session)

    # Gate 1: Env opt-in & separate keys
    env_enabled = bool(settings.real_account_enabled)
    keys_ok = False
    keys_reason = "REAL_ACCOUNT_ENABLED is false (OFF by default)."
    if env_enabled:
        try:
            assert_separate_real_keys(
                settings.binance_demo_api_key,
                settings.binance_demo_api_secret,
                settings.binance_real_api_key,
                settings.binance_real_api_secret,
            )
            keys_ok = True
            keys_reason = "Dedicated real API keys configured separately from demo keys."
        except SafetyViolationError as exc:
            keys_reason = str(exc)

    # Gate 2: Active approved model MUST ALSO pass strict validity & integrity audit!
    candidate_models = list(
        session.scalars(
            select(ModelVersion)
            .where(
                ModelVersion.status == "active",
                ModelVersion.approved_for_auto.is_(True),
            )
            .order_by(ModelVersion.promoted_at.desc())
        ).all()
    )
    approved_model: ModelVersion | None = None
    invalid_active_notes: list[str] = []
    for cm in candidate_models:
        expected_tf = (
            ALL_MARKET_AI_TIMEFRAME
            if (cm.symbol or "").upper().strip() == ALL_MARKET_AI_SYMBOL
            else None
        )
        ok_m, m_reasons = is_model_valid_for_active(
            cm.metrics_json,
            val_start=cm.val_start,
            val_end=cm.val_end,
            expected_timeframe=expected_tf,
            model_timeframe=cm.timeframe,
        )
        if ok_m:
            approved_model = cm
            break
        invalid_active_notes.append(f"{cm.version_tag}: {'; '.join(m_reasons[:2])}")

    model_ok = approved_model is not None
    if approved_model is not None:
        model_reason = f"Approved valid active model: {approved_model.version_tag} ({approved_model.symbol})"
    elif invalid_active_notes:
        model_reason = f"No valid approved model (rejected invalid active: {'; '.join(invalid_active_notes[:2])})."
    else:
        model_reason = "No active model with approved_for_auto=True."

    # Gate 3: >= 3 months (90 days) profitable demo results after all costs
    demo_track = compute_demo_track_record(session)

    # Gate 4: API key withdrawal permission check (refuses enableWithdrawals=True)
    withdrawals_ok = False
    withdrawals_reason = "Key permissions not verified yet."
    if keys_ok and (check_live_key_permissions or restrictions_fetcher is not None):
        try:
            restr = fetch_real_api_restrictions(
                settings.binance_real_api_key,
                settings.binance_real_api_secret,
                restrictions_fetcher=restrictions_fetcher,
            )
            assert_no_withdrawal_permission(restr)
            withdrawals_ok = True
            withdrawals_reason = "Verified: enableWithdrawals=False and enableInternalTransfer=False."
        except Exception as exc:
            withdrawals_ok = False
            withdrawals_reason = redact_text(str(exc))
    elif not keys_ok:
        withdrawals_reason = "Configure dedicated real API keys first."

    # Gate 5 & 6: Kill switch & operator confirmation
    kill_ok = not state.kill_switch_triggered
    confirmed_ok = bool(state.operator_confirmed)

    can_enable = env_enabled and keys_ok and model_ok and demo_track["passed"] and withdrawals_ok and kill_ok
    is_live_ready = can_enable and state.enabled and confirmed_ok

    report = {
        "enabled": state.enabled,
        "is_live_ready": is_live_ready,
        "can_enable_on_confirm": can_enable,
        "operator_confirmed": state.operator_confirmed,
        "confirmed_by": state.confirmed_by,
        "confirmed_at": state.confirmed_at.isoformat() if state.confirmed_at else None,
        "kill_switch_triggered": state.kill_switch_triggered,
        "kill_switch_reason": state.kill_switch_reason,
        "hard_limits": {
            "capital_cap_usdt": state.capital_cap_usdt,
            "max_leverage": state.max_leverage,
            "max_risk_per_trade_pct": state.max_risk_per_trade_pct,
            "max_daily_loss_pct": state.max_daily_loss_pct,
            "max_open_trades": state.max_open_trades,
            "margin_mode": "isolated",
            "stop_loss_required": True,
        },
        "gates": {
            "env_opt_in": {"passed": env_enabled, "reason": "REAL_ACCOUNT_ENABLED=true" if env_enabled else "REAL_ACCOUNT_ENABLED=false (OFF by default)"},
            "separate_keys": {"passed": keys_ok, "reason": keys_reason},
            "no_withdrawals": {"passed": withdrawals_ok, "reason": withdrawals_reason},
            "approved_model": {"passed": model_ok, "reason": model_reason, "model_id": approved_model.id if approved_model else None},
            "demo_3m_profitable": demo_track,
            "kill_switch_clear": {"passed": kill_ok, "reason": "Clear" if kill_ok else (state.kill_switch_reason or "Triggered")},
        },
        "required_confirm_phrase": REAL_ACCOUNT_CONFIRM_PHRASE,
    }
    state.last_eligibility_check_json = report
    state.updated_at = datetime.now(timezone.utc)
    session.commit()
    return report


def enable_real_account(
    session: Session,
    confirm_phrase: str,
    confirmed_by: str,
    restrictions_fetcher: Callable[[str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Enable Real Account ONLY if all gates pass, withdrawals are disabled, and phrase matches."""
    if (confirm_phrase or "").strip() != REAL_ACCOUNT_CONFIRM_PHRASE:
        raise SafetyViolationError(
            f"Confirmation phrase mismatch. Must exactly match: {REAL_ACCOUNT_CONFIRM_PHRASE!r}"
        )

    elig = evaluate_real_account_eligibility(
        session,
        restrictions_fetcher=restrictions_fetcher,
        check_live_key_permissions=True,
    )
    if not elig["can_enable_on_confirm"]:
        failed = [
            f"{name}: {g['reason']}"
            for name, g in elig["gates"].items()
            if not g["passed"]
        ]
        raise SafetyViolationError(
            "Cannot enable Real Account; failed mandatory safety gates: " + " | ".join(failed)
        )

    state = get_or_create_real_account_state(session)
    now = datetime.now(timezone.utc)
    state.enabled = True
    state.operator_confirmed = True
    state.confirmed_by = confirmed_by
    state.confirmed_at = now
    state.confirmed_model_id = elig["gates"]["approved_model"]["model_id"]
    state.updated_at = now
    session.commit()

    msg = f"REAL ACCOUNT ENABLED by {confirmed_by} (cap=${state.capital_cap_usdt:.0f}, max_trades={state.max_open_trades}, max_lev={state.max_leverage}x)."
    record_system_log(session, "CRITICAL", "real_account", msg)
    dispatch_alert(session, "CRITICAL", "real_account_enabled", msg)
    return evaluate_real_account_eligibility(
        session, restrictions_fetcher=restrictions_fetcher, check_live_key_permissions=True
    )


def disable_real_account(session: Session, actor: str = "admin", reason: str = "operator_disabled") -> dict[str, Any]:
    state = get_or_create_real_account_state(session)
    state.enabled = False
    state.operator_confirmed = False
    state.updated_at = datetime.now(timezone.utc)
    session.commit()
    record_system_log(session, "WARNING", "real_account", f"Real Account disabled by {actor}: {reason}")
    return evaluate_real_account_eligibility(session)


def trigger_real_kill_switch(session: Session, reason: str, actor: str = "system") -> RealAccountState:
    state = get_or_create_real_account_state(session)
    state.enabled = False
    state.kill_switch_triggered = True
    state.kill_switch_reason = reason
    state.updated_at = datetime.now(timezone.utc)
    session.commit()
    session.refresh(state)
    msg = f"REAL ACCOUNT KILL SWITCH TRIGGERED by {actor}: {reason}"
    record_system_log(session, "CRITICAL", "real_account", msg)
    dispatch_alert(session, "CRITICAL", "real_account_kill_switch", msg)
    return state


def reset_real_kill_switch(session: Session, actor: str = "admin") -> RealAccountState:
    state = get_or_create_real_account_state(session)
    state.kill_switch_triggered = False
    state.kill_switch_reason = None
    state.enabled = False  # Always stays OFF until operator re-confirms explicitly!
    state.operator_confirmed = False
    state.updated_at = datetime.now(timezone.utc)
    session.commit()
    session.refresh(state)
    record_system_log(session, "WARNING", "real_account", f"Real Account kill switch reset by {actor} (stays OFF).")
    return state


class BinanceRealExecutor:
    """Strictly gated Real USDT-M Futures executor (OFF by default; NEVER used in demo or tests without mocks).

    Enforces ALL 6 gates + $100 capital cap + 1% risk ($1) + 3% daily loss ($3) + max 2 open trades +
    isolated margin + fail-close exchange stop-loss + withdrawal-permission refusal.
    """

    def __init__(
        self,
        exchange: Any | None = None,
        restrictions_fetcher: Callable[[str, str], dict[str, Any]] | None = None,
    ) -> None:
        settings = get_settings()
        assert_separate_real_keys(
            settings.binance_demo_api_key,
            settings.binance_demo_api_secret,
            settings.binance_real_api_key,
            settings.binance_real_api_secret,
        )
        restr = fetch_real_api_restrictions(
            settings.binance_real_api_key,
            settings.binance_real_api_secret,
            restrictions_fetcher=restrictions_fetcher,
        )
        assert_no_withdrawal_permission(restr)

        if exchange is not None:
            self.exchange = exchange
        else:
            self.exchange = ccxt.binanceusdm(
                {
                    "apiKey": settings.binance_real_api_key,
                    "secret": settings.binance_real_api_secret,
                    "enableRateLimit": True,
                }
            )
        api_urls = getattr(self.exchange, "urls", {}).get("api") or {}
        if not api_urls:
            raise SafetyViolationError("Real exchange missing api urls map.")
        for k, v in api_urls.items():
            if str(k).lower().startswith("dapi"):
                continue
            assert_binance_real_url(str(v))
        self._restrictions_fetcher = restrictions_fetcher

    def execute_real(
        self,
        session: Session,
        decision: RiskDecision,
        client_order_id: str,
    ) -> Trade:
        """Re-verify ALL 6 gates, $100 capital cap, max 2 open real trades, 1% risk, 3% daily loss,
        and fail-close exchange stop-loss before submitting any real order."""
        elig = evaluate_real_account_eligibility(
            session,
            restrictions_fetcher=self._restrictions_fetcher,
            check_live_key_permissions=True,
        )
        if not elig["is_live_ready"]:
            raise SafetyViolationError(
                "Refusing real order: Real Account is NOT enabled or failed mandatory eligibility gates."
            )

        assert_market_config(MARKET_TYPE_FUTURES, decision.leverage, "isolated", "one_way")

        # Separate real-only open trades & daily loss tracking (account_env == 'real')
        open_real = list(
            session.scalars(
                select(Trade).where(
                    Trade.account_env == ACCOUNT_ENV_REAL,
                    Trade.status == "open",
                )
            ).all()
        )
        if len(open_real) >= REAL_ACCOUNT_MAX_OPEN_TRADES:
            raise SafetyViolationError(
                f"Real Account max open trades ({REAL_ACCOUNT_MAX_OPEN_TRADES}) reached."
            )
        if any(t.symbol == decision.symbol for t in open_real):
            raise SafetyViolationError(
                f"Real Account already has an open position on {decision.symbol}."
            )

        # Enforce 3% daily loss limit on $100 capital cap ($3.00)
        today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        today_real_closed = list(
            session.scalars(
                select(Trade).where(
                    Trade.account_env == ACCOUNT_ENV_REAL,
                    Trade.status == "closed",
                    Trade.closed_at >= today_start,
                )
            ).all()
        )
        today_real_pnl = sum(float(t.pnl or 0.0) for t in today_real_closed)
        if today_real_pnl <= -(REAL_ACCOUNT_MAX_CAPITAL_USDT * REAL_ACCOUNT_MAX_DAILY_LOSS_PCT):
            trigger_real_kill_switch(
                session,
                f"Real 3% daily loss limit breached (${today_real_pnl:.2f} <= -$3.00).",
            )
            raise SafetyViolationError("Real Account 3% daily loss limit breached; kill switch tripped.")

        # Enforce <= 1% risk of $100 capital cap ($1.00 max risk per trade!)
        actual_risk = decision.qty * abs(decision.entry_price - decision.stop_loss)
        max_real_risk = REAL_ACCOUNT_MAX_CAPITAL_USDT * REAL_ACCOUNT_MAX_RISK_PER_TRADE_PCT
        if actual_risk > max_real_risk + 1e-9:
            raise SafetyViolationError(
                f"Real trade risk ${actual_risk:.2f} exceeds 1% of $100 cap (${max_real_risk:.2f})."
            )
        margin_req = (decision.qty * decision.entry_price) / decision.leverage
        if margin_req > REAL_ACCOUNT_MAX_CAPITAL_USDT:
            raise SafetyViolationError(
                f"Real isolated margin ${margin_req:.2f} exceeds $100 capital cap."
            )

        # Idempotency guard
        existing = session.scalar(
            select(Trade).where(
                Trade.account_env == ACCOUNT_ENV_REAL,
                Trade.client_order_id == client_order_id,
            )
        )
        if existing is not None:
            return existing

        if hasattr(self.exchange, "load_markets") and not getattr(self.exchange, "markets", None):
            self.exchange.load_markets()

        ccxt_sym = _ccxt_symbol(decision.symbol, MARKET_TYPE_FUTURES)
        try:
            self.exchange.set_position_mode(False, ccxt_sym)
        except Exception as exc:
            if "No need to change position side" not in str(exc) and "-4059" not in str(exc):
                raise
        try:
            self.exchange.set_margin_mode("isolated", ccxt_sym)
        except Exception as exc:
            if "No need to change margin type" not in str(exc) and "-4046" not in str(exc):
                raise
        self.exchange.set_leverage(decision.leverage, ccxt_sym)

        entry_side = "buy" if decision.side == "long" else "sell"
        close_side = "sell" if decision.side == "long" else "buy"
        entry = self.exchange.create_order(
            symbol=ccxt_sym,
            type="market",
            side=entry_side,
            amount=decision.qty,
            params={"newClientOrderId": client_order_id},
        )
        filled_px = float(entry.get("average") or entry.get("price") or decision.entry_price)
        filled_qty = float(entry.get("filled") or entry.get("amount") or decision.qty)

        # Mandatory fail-close stop-loss
        try:
            liq = assert_stop_before_liquidation(
                decision.side, filled_px, decision.stop_loss, decision.leverage
            )
            sl_order = self.exchange.create_order(
                symbol=ccxt_sym,
                type="STOP_MARKET",
                side=close_side,
                amount=filled_qty,
                price=None,
                params={
                    "stopPrice": decision.stop_loss,
                    "reduceOnly": True,
                    "workingType": "MARK_PRICE",
                },
            )
            sl_id = str(sl_order.get("id") or "")
            if not sl_id:
                raise RuntimeError("Empty real stop_order_id.")
        except Exception as stop_exc:
            self.exchange.create_order(
                symbol=ccxt_sym,
                type="market",
                side=close_side,
                amount=filled_qty,
                params={"reduceOnly": True},
            )
            trigger_real_kill_switch(session, f"Real SL failed; position fail-closed: {stop_exc}")
            raise StopLossPlacementFailedError(
                f"Real stop-loss failed ({stop_exc}); position fail-closed & real kill switch tripped."
            ) from stop_exc

        trade = Trade(
            account_env=ACCOUNT_ENV_REAL,
            symbol=decision.symbol,
            broker="binance_real_usdtm_futures",
            market_type=MARKET_TYPE_FUTURES,
            leverage=decision.leverage,
            selected_leverage=decision.selected_leverage or decision.leverage,
            coin_exchange_max_leverage=decision.coin_exchange_max_leverage,
            leverage_reason=decision.leverage_reason,
            margin_mode="isolated",
            broker_order_id=str(entry.get("id") or ""),
            client_order_id=client_order_id,
            stop_order_id=sl_id,
            side=decision.side,
            qty=filled_qty,
            entry_price=filled_px,
            stop_loss=decision.stop_loss,
            take_profit=decision.take_profit,
            max_hold_until=decision.max_hold_until,
            risk_pct=actual_risk / REAL_ACCOUNT_MAX_CAPITAL_USDT,
            liquidation_price=liq,
            status="open",
            reason="real_account_gated_entry",
            model_version_id=decision.model_version_id,
        )
        session.add(trade)
        session.commit()
        session.refresh(trade)
        return trade
