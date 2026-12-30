"""Scanner runtime service persisting ranked signals & enforcing signal_only / approved-model gates."""

from __future__ import annotations

from datetime import datetime, timezone
import uuid

import lightgbm as lgb
import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import BotState, ModelVersion, ScannerSignal, Trade
from app.indicators.engine import compute_indicators
from app.risk.engine import get_or_create_bot_state
from app.safety import (
    EXECUTION_MODE_AUTO_DEMO,
    EXECUTION_MODE_SIGNAL_ONLY,
    MARKET_TYPE_FUTURES,
    SafetyViolationError,
    assert_execution_mode_allowed,
)
from app.scanner.portfolio_risk import OpenPositionSpec, PortfolioRiskEngine
from app.scanner.ranker import RankedCandidate, rank_candidates_from_features

SCANNER_BOT_SYMBOL = "SCANNER_TOP30"


def get_scanner_bot_state(session: Session) -> BotState:
    return get_or_create_bot_state(session, SCANNER_BOT_SYMBOL, MARKET_TYPE_FUTURES, leverage=2)


def run_scanner_evaluation(
    session: Session,
    model: lgb.Booster,
    candles_by_symbol: dict[str, pd.DataFrame],
    equity: float,
    day_start_equity: float,
    spreads_bps: dict[str, float] | None = None,
    funding_rates_8h: dict[str, float] | None = None,
    min_edge_pct: float = 0.0020,
    horizon_hours: int = 12,
    max_hold_bars: int = 12,
) -> list[ScannerSignal]:
    """Rank universe coins, apply portfolio risk & correlation checks, enforce signal_only/approval gate,
    and persist results to `scanner_signals` in PostgreSQL."""
    bot = get_scanner_bot_state(session)
    active_model = session.get(ModelVersion, bot.active_model_id) if bot.active_model_id else None

    # Enforce approved-model requirement whenever execution_mode is auto_demo.
    auto_allowed = False
    if bot.execution_mode == EXECUTION_MODE_AUTO_DEMO:
        assert_execution_mode_allowed(
            execution_mode=bot.execution_mode,
            active_model_status=active_model.status if active_model else None,
            active_model_approved_for_auto=bool(active_model.approved_for_auto)
            if active_model
            else False,
        )
        auto_allowed = True

    latest_rows: dict[str, pd.Series] = {}
    returns_by_symbol: dict[str, pd.Series] = {}
    for sym, df in candles_by_symbol.items():
        if len(df) < 60:
            continue
        ind = compute_indicators(df)
        latest_rows[sym] = ind.iloc[-1]
        returns_by_symbol[sym] = ind["log_ret_1"]

    ranked: list[RankedCandidate] = rank_candidates_from_features(
        model=model,
        latest_rows_by_symbol=latest_rows,
        spreads_bps=spreads_bps,
        funding_rates_8h=funding_rates_8h,
        min_edge_pct=min_edge_pct,
        horizon_hours=horizon_hours,
        leverage=bot.leverage,
        max_hold_bars=max_hold_bars,
    )

    open_db_trades = list(
        session.scalars(
            select(Trade).where(
                Trade.market_type == MARKET_TYPE_FUTURES,
                Trade.status == "open",
            )
        ).all()
    )
    open_specs = [
        OpenPositionSpec(
            symbol=t.symbol,
            side=t.side,
            risk_pct=float(t.risk_pct),
            entry_price=float(t.entry_price),
            stop_loss=float(t.stop_loss),
            take_profit=float(t.take_profit or 0.0),
            qty=float(t.qty),
        )
        for t in open_db_trades
    ]

    risk_engine = PortfolioRiskEngine(leverage=bot.leverage)
    batch_id = f"scan_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:8]}"
    persisted: list[ScannerSignal] = []

    for cand in ranked:
        if not cand.passes_min_edge:
            action = "no_trade_below_min_edge"
            reason = (
                f"expected_net_return={cand.expected_net_return:.4%} < min_edge={min_edge_pct:.4%}"
            )
            corr_max = 0.0
        else:
            dec = risk_engine.evaluate_candidate(
                symbol=cand.symbol,
                side=cand.side,
                entry_price=cand.entry_price,
                stop_loss=cand.stop_loss,
                take_profit=cand.take_profit,
                equity=equity,
                day_start_equity=day_start_equity,
                open_positions=open_specs,
                returns_by_symbol=returns_by_symbol,
                kill_switch_active=bot.kill_switch_triggered,
            )
            corr_max = dec.max_correlation
            if not dec.approved:
                action = "blocked_by_portfolio_risk"
                reason = dec.reason
            elif bot.execution_mode == EXECUTION_MODE_SIGNAL_ONLY or not auto_allowed:
                action = "signal_only"
                reason = "Signal recorded; bot is in signal_only mode (no order placed)."
                # Account for hypothetical slot/risk if multiple signals are ranked in one batch
                open_specs.append(
                    OpenPositionSpec(
                        symbol=cand.symbol,
                        side=cand.side,
                        risk_pct=dec.risk_pct,
                        entry_price=cand.entry_price,
                        stop_loss=dec.stop_loss,
                        take_profit=dec.take_profit,
                        qty=dec.qty,
                    )
                )
            else:
                action = "ready_for_auto_demo"
                reason = "Approved by portfolio risk and approved active model."
                open_specs.append(
                    OpenPositionSpec(
                        symbol=cand.symbol,
                        side=cand.side,
                        risk_pct=dec.risk_pct,
                        entry_price=cand.entry_price,
                        stop_loss=dec.stop_loss,
                        take_profit=dec.take_profit,
                        qty=dec.qty,
                    )
                )

        row = ScannerSignal(
            scan_batch_id=batch_id,
            symbol=cand.symbol,
            market_type=MARKET_TYPE_FUTURES,
            side=cand.side,
            expected_gross_return=cand.expected_gross_return,
            expected_net_return=cand.expected_net_return,
            estimated_cost=cand.estimated_cost,
            spread_bps=cand.spread_bps,
            funding_rate_8h=cand.funding_rate_8h,
            entry_price=cand.entry_price,
            stop_loss=cand.stop_loss,
            take_profit=cand.take_profit,
            max_hold_bars=cand.max_hold_bars,
            correlation_max=corr_max,
            action_taken=action,
            reason=reason,
            model_version_id=active_model.id if active_model else None,
        )
        session.add(row)
        persisted.append(row)

    session.commit()
    for r in persisted:
        session.refresh(r)
    return persisted
