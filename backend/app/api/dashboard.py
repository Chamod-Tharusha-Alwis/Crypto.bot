"""Module 7 & 8: Dashboard overview, Start/Stop, Kill Switch, signal-only/auto-demo gate,
leverage locks, model rollback, Resend test-alert endpoint, and multi-coin scanner API."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.analysis.news import fetch_untrusted_news_snapshot
from app.analysis.safety_filter import (
    evaluate_market_safety,
    load_incident_first_seen_from_db,
    persist_and_notify_safety_decision,
)
from app.config import get_settings
from app.db.models import (
    Alert,
    BotState,
    Candle,
    DataQualityLog,
    EquitySnapshot,
    MarketSafetyDecision,
    ModelVersion,
    RuntimeHeartbeat,
    ScannerSignal,
    SystemLog,
    Trade,
)
from app.api.live_market import (
    close_open_demo_position,
    fetch_enriched_market_symbols,
    fetch_live_account_summary,
    fetch_live_candles_with_forming,
    fetch_live_positions,
    fetch_live_ticker,
    invalidate_live_market_caches,
    open_test_demo_trade,
)
from app.api.performance import get_bot_performance, get_model_performance
from app.api.reports import get_profit_report, render_profit_report_csv
from app.runtime.preflight import run_system_preflight
from app.execution.binance_demo import StopLossPlacementFailedError
from app.observability.alerts import dispatch_alert
from app.observability.daily_report import send_daily_summary_email
from app.observability.logging import record_system_log, redact_text
from app.retraining.scheduler import get_scheduler_status, train_and_evaluate_all_bots
from app.retraining.service import retrain_and_maybe_promote, rollback_model
from app.risk.engine import get_or_create_bot_state, reset_kill_switch, trigger_kill_switch
from app.risk.real_account import (
    disable_real_account,
    enable_real_account,
    evaluate_real_account_eligibility,
    reset_real_kill_switch,
    trigger_real_kill_switch,
)
from app.risk.trading_settings import (
    HARD_SAFETY_LIMITS,
    TRADING_PRESETS,
    get_or_create_trading_settings,
    list_trading_settings_history,
    preview_trade_with_settings,
    serialize_trading_settings,
    update_trading_settings,
)
from app.runtime.supervisor import (
    HOURLY_WORKER_NAME,
    DemoTradingSupervisor,
    collect_latest_demo_market_data,
)
from app.safety import (
    EXECUTION_MODE_AUTO_DEMO,
    FUTURES_MAX_LEVERAGE,
    LOCKED_TRADING_MODE,
    MARKET_TYPE_FUTURES,
    MARKET_TYPE_MT5_DEMO,
    MARKET_TYPE_SPOT,
    REAL_MONEY_ENABLED,
    SafetyViolationError,
    assert_execution_mode_allowed,
    assert_leverage_mode_allowed,
    assert_market_config,
)
from app.scanner.all_coin import (
    ALL_MARKET_AI_SYMBOL,
    ALL_MARKET_AI_TIMEFRAME,
    audit_model_metrics,
    is_model_valid_for_active,
    run_all_market_ai_scan,
    train_universal_cross_coin_model,
)
from app.scanner.service import SCANNER_BOT_SYMBOL
from app.scanner.universe import fetch_top_usdtm_perpetuals

DEFAULT_BOTS: tuple[tuple[str, str, int], ...] = (
    (ALL_MARKET_AI_SYMBOL, MARKET_TYPE_FUTURES, 2),
    ("BTCUSDT", MARKET_TYPE_FUTURES, 2),
    ("BTCUSDT", MARKET_TYPE_SPOT, 1),
    ("XAUUSD", MARKET_TYPE_MT5_DEMO, 2),
    (SCANNER_BOT_SYMBOL, MARKET_TYPE_FUTURES, 2),
)


class KillSwitchRequest(BaseModel):
    reason: str = Field(default="manual_dashboard_kill_switch", min_length=1, max_length=256)


class LeverageUpdateRequest(BaseModel):
    leverage: int
    leverage_mode: str | None = Field(default=None, pattern="^(auto|manual)$")


class ParseSignalRequest(BaseModel):
    raw_text: str = Field(min_length=3, max_length=4000)
    source: str = Field(default="manual_paste", max_length=120)
    reference_price: float | None = Field(default=None, gt=0)
    is_liquid_coin: bool = True


class ClosePaperSignalRequest(BaseModel):
    exit_price: float = Field(gt=0)


class ProviderAutoTradeRequest(BaseModel):
    enabled: bool


class ManualCloseRequest(BaseModel):
    reason: str = Field(default="manual_dashboard_emergency_close", min_length=1, max_length=256)


class RunAiScanRequest(BaseModel):
    collect_candles: bool = Field(default=True)
    shortlist_n: int = Field(default=40, ge=5, le=60)
    candle_limit: int = Field(default=60, ge=20, le=300)
    timeframe: str = Field(default="30m")


class ExecutionModeUpdateRequest(BaseModel):
    execution_mode: str = Field(pattern="^(signal_only|experimental_demo_auto|auto_demo)$")
    confirm_experimental: bool = False


class RealAccountEnableRequest(BaseModel):
    confirm_phrase: str = Field(min_length=1, max_length=128)


class RollbackRequest(BaseModel):
    target_model_id: int | None = None


class BackfillRequest(BaseModel):
    limit: int = Field(default=800, ge=50, le=1000)
    include_top30: bool = Field(default=True)
    top_n: int = Field(default=30, ge=0, le=30)
    timeframe: str = Field(default="1h")


class TrainNowRequest(BaseModel):
    symbol: str = Field(default="BTCUSDT", min_length=3, max_length=20)
    market_type: str = Field(default=MARKET_TYPE_FUTURES)
    timeframe: str | None = Field(default=None)


class TradingSettingsUpdateRequest(BaseModel):
    preset_name: str = Field(default="custom")
    simulated_capital_usdt: float = Field(default=100.0, ge=10.0, le=1_000_000.0)
    min_leverage: int = Field(ge=1, le=5)
    max_leverage: int = Field(ge=1, le=5)
    risk_per_trade_pct: float = Field(gt=0.0, le=0.01)
    daily_loss_limit_pct: float = Field(gt=0.0, le=0.03)
    max_total_open_risk_pct: float = Field(gt=0.0, le=0.03)
    max_open_trades: int = Field(ge=1, le=10)
    allowed_direction: str = Field(default="both")
    coin_whitelist: list[str] = Field(default_factory=list)
    coin_blacklist: list[str] = Field(default_factory=list)
    min_ai_confidence: float = Field(ge=0.50, le=0.95)
    min_expected_net_return_pct: float = Field(ge=0.0, le=0.10)
    sl_atr_multiplier: float = Field(ge=0.5, le=5.0)
    tp_rr_ratio: float = Field(ge=1.0, le=6.0)
    max_hold_bars: int = Field(ge=1, le=168)
    early_exit_mode: str = Field(default="alert_only", pattern="^(off|alert_only|auto)$")
    sizing_profile: str = Field(default="standard", pattern="^(standard|aggressive_demo)$")
    confirm_aggressive: bool = False
    note: str | None = Field(default=None, max_length=500)


class TradingSettingsPreviewRequest(BaseModel):
    settings: TradingSettingsUpdateRequest
    symbol: str = Field(default="BTCUSDT", min_length=3, max_length=20)
    side: str = Field(default="long")
    entry_price: float = Field(default=65_000.0, gt=0.0)
    atr_pct: float = Field(default=0.012, gt=0.0, le=0.5)
    account_equity: float = Field(default=10_000.0, gt=0.0)
    safety_filter_decision: str = Field(default="TRADE")
    coin_exchange_max_leverage: int | None = Field(default=None, ge=1, le=125)
    mmr: float | None = Field(default=None, ge=0.0, le=0.25)


def _bot_expected_timeframe(symbol: str) -> str:
    return ALL_MARKET_AI_TIMEFRAME if symbol.upper().strip() == ALL_MARKET_AI_SYMBOL else "1h"


def _evaluate_bot_model_validity(
    bot_symbol: str, active_model: ModelVersion | None
) -> tuple[bool, list[str]]:
    if active_model is None:
        return (False, ["No valid model"])
    sym_u = bot_symbol.upper().strip()
    is_multi = sym_u in (ALL_MARKET_AI_SYMBOL, SCANNER_BOT_SYMBOL)
    expected_tf = _bot_expected_timeframe(bot_symbol) if sym_u == ALL_MARKET_AI_SYMBOL else None
    return is_model_valid_for_active(
        active_model.metrics_json,
        val_start=active_model.val_start,
        val_end=active_model.val_end,
        expected_timeframe=expected_tf,
        model_timeframe=active_model.timeframe,
        multi_coin=is_multi,
    )


def _verify_auto_model_approval(db: Session, state: BotState, target_mode: str) -> None:
    active_model = db.get(ModelVersion, state.active_model_id) if state.active_model_id else None
    valid_ok, invalid_reasons = _evaluate_bot_model_validity(state.symbol, active_model)
    if target_mode == EXECUTION_MODE_AUTO_DEMO and not valid_ok:
        raise SafetyViolationError(
            f"auto_demo blocked: No valid model ({'; '.join(invalid_reasons)}). Running signal-only."
        )
    assert_execution_mode_allowed(
        execution_mode=target_mode,
        active_model_status=active_model.status if active_model else None,
        active_model_approved_for_auto=bool(active_model.approved_for_auto)
        if active_model
        else False,
        account_env=state.account_env,
    )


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
        current_user: Any = Depends(auth_dep),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        settings = get_settings()
        # Ensure default separated bots exist (all start STOPPED and in signal_only mode).
        for sym, mtype, lev in DEFAULT_BOTS:
            get_or_create_bot_state(db, sym, mtype, leverage=lev)

        core_bot_keys = {(sym, mtype) for sym, mtype, _ in DEFAULT_BOTS}
        all_bots = list(
            db.scalars(select(BotState).order_by(BotState.symbol, BotState.market_type)).all()
        )
        # Filter out transient per-coin RiskEngine rows so Tab 1 shows the 5 core bots
        # (plus any explicitly running or kill-switched bot so no active hazard is ever hidden).
        bots = [
            b
            for b in all_bots
            if (b.symbol, b.market_type) in core_bot_keys
            or b.running
            or b.kill_switch_triggered
        ]
        active_model_ids = {b.active_model_id for b in bots if b.active_model_id is not None}
        model_map = (
            {
                m.id: m
                for m in db.scalars(
                    select(ModelVersion).where(ModelVersion.id.in_(active_model_ids))
                ).all()
            }
            if active_model_ids
            else {}
        )

        trade_stmt = select(Trade).order_by(Trade.opened_at.desc()).limit(100)
        if getattr(current_user, "role", "admin") != "admin" and getattr(current_user, "id", None) is not None:
            trade_stmt = trade_stmt.where(Trade.owner_user_id == int(current_user.id))
        eq_stmt = select(EquitySnapshot).order_by(EquitySnapshot.timestamp.asc()).limit(500)
        model_stmt = select(ModelVersion).order_by(ModelVersion.created_at.desc()).limit(50)
        dq_stmt = select(DataQualityLog).order_by(DataQualityLog.checked_at.desc()).limit(30)
        sig_stmt = select(ScannerSignal).order_by(ScannerSignal.created_at.desc()).limit(50)

        if symbol:
            sym_u = symbol.upper().strip()
            trade_stmt = trade_stmt.where(Trade.symbol == sym_u)
            eq_stmt = eq_stmt.where(EquitySnapshot.symbol == sym_u)
            model_stmt = model_stmt.where(ModelVersion.symbol == sym_u)
            dq_stmt = dq_stmt.where(DataQualityLog.symbol == sym_u)
            sig_stmt = sig_stmt.where(ScannerSignal.symbol == sym_u)
        if market_type:
            trade_stmt = trade_stmt.where(Trade.market_type == market_type)
            eq_stmt = eq_stmt.where(EquitySnapshot.market_type == market_type)
            model_stmt = model_stmt.where(ModelVersion.market_type == market_type)
            dq_stmt = dq_stmt.where(DataQualityLog.market_type == market_type)
            sig_stmt = sig_stmt.where(ScannerSignal.market_type == market_type)

        trades = list(db.scalars(trade_stmt).all())
        equity_snaps = list(db.scalars(eq_stmt).all())
        models = list(db.scalars(model_stmt).all())
        dq_logs = list(db.scalars(dq_stmt).all())
        scanner_signals = list(db.scalars(sig_stmt).all())
        alerts = list(db.scalars(select(Alert).order_by(Alert.created_at.desc()).limit(30)).all())
        sys_logs = list(
            db.scalars(select(SystemLog).order_by(SystemLog.created_at.desc()).limit(40)).all()
        )
        safety_decisions = list(
            db.scalars(
                select(MarketSafetyDecision)
                .order_by(MarketSafetyDecision.evaluated_at.desc())
                .limit(20)
            ).all()
        )
        heartbeats = list(db.scalars(select(RuntimeHeartbeat)).all())
        candle_agg = db.execute(
            select(
                Candle.symbol,
                Candle.market_type,
                Candle.timeframe,
                func.count().label("candle_count"),
                func.max(Candle.close_time).label("latest_close_time"),
            )
            .group_by(Candle.symbol, Candle.market_type, Candle.timeframe)
            .order_by(Candle.symbol, Candle.market_type)
        ).all()
        hourly_hb = next((h for h in heartbeats if h.worker_name == HOURLY_WORKER_NAME), None)

        closed_trades = [t for t in trades if t.status == "closed"]
        realized_pnl = sum(float(t.pnl or 0.0) for t in closed_trades)
        wins = sum(1 for t in closed_trades if (t.pnl or 0.0) > 0)
        win_rate = (wins / len(closed_trades)) if closed_trades else 0.0
        max_dd = max((float(e.drawdown_pct) for e in equity_snaps), default=0.0)
        if closed_trades:
            ts_row = get_or_create_trading_settings(db)
            start_cap = float(getattr(ts_row, "simulated_capital_usdt", 100.0) or 100.0)
            eq_val = start_cap
            peak_val = start_cap
            cum_pnl = 0.0
            for tr in sorted(closed_trades, key=lambda t: t.closed_at or t.opened_at or datetime.now(timezone.utc)):
                cum_pnl += float(tr.pnl or 0.0)
                eq_val = start_cap + cum_pnl
                peak_val = max(peak_val, eq_val)
                if peak_val > 0:
                    max_dd = max(max_dd, (peak_val - eq_val) / peak_val)
        total_fees = sum(float(t.fee or 0.0) for t in trades)
        total_funding = sum(float(t.funding_paid or 0.0) for t in trades)

        # Live Real Account Gate status (accurate banner status instead of "permanently disabled")
        real_gate_raw = evaluate_real_account_eligibility(db)
        real_gates = real_gate_raw.get("gates") or {}
        gates_passed = sum(1 for g in real_gates.values() if isinstance(g, dict) and g.get("passed"))
        gates_total = len(real_gates)
        if real_gate_raw.get("kill_switch_triggered"):
            gate_label = "REAL ACCOUNT GATE: KILL SWITCH ACTIVE (DEMO ONLY)"
        elif real_gate_raw.get("is_live_ready"):
            gate_label = "REAL ACCOUNT GATE: ENABLED (MAX $100 CAP)"
        elif real_gate_raw.get("enabled"):
            gate_label = f"REAL ACCOUNT GATE: LOCKED ({gates_passed}/{gates_total} GATES PASSED)"
        else:
            gate_label = f"DEMO MODE — REAL ACCOUNT OFF ({gates_passed}/{gates_total} GATES PASSED)"

        # "Why no trades" live diagnostic summary (bot mode, safety reason, skip counts)
        primary_bot = next(
            (b for b in bots if b.symbol == ALL_MARKET_AI_SYMBOL and b.market_type == MARKET_TYPE_FUTURES),
            bots[0] if bots else None,
        )
        latest_safety = safety_decisions[0] if safety_decisions else None
        latest_freshness = (latest_safety.data_freshness_json or {}) if latest_safety else {}
        paused_syms = list(latest_freshness.get("paused_symbols") or [])

        latest_batch_id = scanner_signals[0].scan_batch_id if scanner_signals else None
        batch_signals = (
            [s for s in scanner_signals if s.scan_batch_id == latest_batch_id]
            if latest_batch_id
            else []
        )
        skip_counts: dict[str, int] = {}
        for s in batch_signals:
            if s.action_taken not in ("executed", "executed_demo", "executed_auto_demo"):
                skip_counts[s.action_taken] = skip_counts.get(s.action_taken, 0) + 1

        why_reasons: list[str] = []
        if primary_bot is not None:
            p_act_m = model_map.get(primary_bot.active_model_id) if primary_bot.active_model_id else None
            p_valid, p_invalid_reasons = _evaluate_bot_model_validity(primary_bot.symbol, p_act_m)
            if primary_bot.kill_switch_triggered:
                why_reasons.append(f"Kill switch active on {primary_bot.symbol}: {primary_bot.kill_switch_reason or 'triggered'}")
            if not primary_bot.running:
                why_reasons.append(f"{primary_bot.symbol} bot is STOPPED (click Start to run).")
            if not p_valid:
                if primary_bot.execution_mode == "experimental_demo_auto" and primary_bot.running:
                    why_reasons.append(
                        f"No valid ML model ({'; '.join(p_invalid_reasons[:2])}) — Experimental Demo Auto ACTIVE "
                        "(trading MTF fallback; switch to Signal-Only to halt orders)."
                    )
                else:
                    why_reasons.append(
                        f"No valid model ({'; '.join(p_invalid_reasons[:2])}) — signal-only until a valid {ALL_MARKET_AI_TIMEFRAME} model passes."
                    )
            if primary_bot.execution_mode == "signal_only":
                why_reasons.append("Execution mode is signal_only (logs signals only; no orders sent).")
            elif primary_bot.execution_mode == "auto_demo":
                if p_act_m is None or not p_act_m.approved_for_auto or not p_valid:
                    why_reasons.append(
                        "Active model is NOT valid/approved_for_auto (auto_demo blocked; running signal-only)."
                    )
        if latest_safety is not None:
            if latest_safety.decision == "PAUSE":
                why_reasons.append(
                    f"Market Safety Filter = PAUSE: {'; '.join(latest_safety.reasons_json or [])}"
                )
            elif latest_safety.decision == "REDUCE":
                why_reasons.append(
                    f"Market Safety Filter = REDUCE (50% size, 1x lev): {'; '.join(latest_safety.reasons_json or [])}"
                )
            if paused_syms:
                why_reasons.append(f"Single-coin hack pause active for: {', '.join(paused_syms)}")
        if skip_counts:
            top_skips = ", ".join(
                f"{k}={v}" for k, v in sorted(skip_counts.items(), key=lambda kv: -kv[1])[:4]
            )
            why_reasons.append(f"Latest scan ({len(batch_signals)} coins) skips: {top_skips}")
        elif not batch_signals:
            why_reasons.append("No AI scan signals recorded yet (click Run AI Scan Now or wait for 30m cycle).")

        # Per-bot "Why no trades" diagnostics across ALL bots
        candle_count_map: dict[tuple[str, str], int] = {}
        for row in candle_agg:
            k = (str(row.symbol).upper(), str(row.market_type))
            candle_count_map[k] = candle_count_map.get(k, 0) + int(row.candle_count)
        open_by_bot_key: dict[tuple[str, str], int] = {}
        for t in trades:
            if t.status == "open":
                k = (t.symbol.upper(), t.market_type)
                open_by_bot_key[k] = open_by_bot_key.get(k, 0) + 1

        per_bot_why: list[dict[str, object]] = []
        bot_validity_map: dict[tuple[str, str], tuple[bool, list[str]]] = {}
        for b in bots:
            b_reasons: list[str] = []
            act_m = model_map.get(b.active_model_id) if b.active_model_id else None
            b_valid, b_invalid_reasons = _evaluate_bot_model_validity(b.symbol, act_m)
            bot_validity_map[(b.symbol, b.market_type)] = (b_valid, b_invalid_reasons)
            is_multi = b.symbol in (ALL_MARKET_AI_SYMBOL, "SCANNER_TOP30")
            c_cnt = (
                sum(cnt for (s_k, mt_k), cnt in candle_count_map.items() if mt_k == MARKET_TYPE_FUTURES)
                if is_multi
                else candle_count_map.get((b.symbol.upper(), b.market_type), 0)
            )
            open_cnt = (
                sum(cnt for (_s, mt_k), cnt in open_by_bot_key.items() if mt_k == MARKET_TYPE_FUTURES)
                if is_multi
                else open_by_bot_key.get((b.symbol.upper(), b.market_type), 0)
            )
            if b.kill_switch_triggered:
                b_reasons.append(f"Kill switch active: {b.kill_switch_reason or 'triggered'} (manual reset required).")
            if not b.running:
                b_reasons.append("Bot is STOPPED.")
            if not b_valid:
                if b.execution_mode == "experimental_demo_auto" and b.running:
                    b_reasons.append(
                        f"No valid ML model ({'; '.join(b_invalid_reasons[:2])}) — Experimental Demo Auto ACTIVE (MTF fallback)."
                    )
                else:
                    b_reasons.append(f"No valid model ({'; '.join(b_invalid_reasons[:2])}) — signal-only.")
            if b.execution_mode == "signal_only":
                b_reasons.append("Mode is signal_only (logs signals only; switch to Experimental Demo Auto or approved Auto-Demo to trade).")
            elif b.execution_mode == "auto_demo" and (act_m is None or not act_m.approved_for_auto or not b_valid):
                b_reasons.append("auto_demo blocked: no valid approved_for_auto model (running signal-only).")
            if c_cnt < 60:
                b_reasons.append(
                    f"Missing closed candles ({c_cnt} stored; "
                    + ("connect MT5 Demo EA for XAUUSD" if b.market_type == MARKET_TYPE_MT5_DEMO else "run Backfill Data")
                    + ")."
                )
            if latest_safety is not None and latest_safety.decision == "PAUSE":
                b_reasons.append(f"Safety Filter PAUSE: {'; '.join(latest_safety.reasons_json or [])}")
            elif b.symbol.upper() in paused_syms:
                b_reasons.append(f"Coin paused by single-coin hack alert ({b.symbol}).")
            if is_multi and skip_counts:
                top_s = ", ".join(f"{k}={v}" for k, v in sorted(skip_counts.items(), key=lambda kv: -kv[1])[:3])
                b_reasons.append(f"Latest scan skips: {top_s}")
            if not b_reasons:
                b_reasons.append(
                    "Ready and scanning on 30m/1h schedule (no qualifying signal above edge/risk gates yet)."
                    if open_cnt == 0
                    else f"Active ({open_cnt} open trade(s))."
                )
            per_bot_why.append(
                {
                    "symbol": b.symbol,
                    "market_type": b.market_type,
                    "running": bool(b.running),
                    "execution_mode": b.execution_mode,
                    "kill_switch_triggered": bool(b.kill_switch_triggered),
                    "active_model_tag": act_m.version_tag if (act_m and b_valid) else None,
                    "active_model_display": act_m.version_tag if (act_m and b_valid) else "No valid model",
                    "active_model_valid": b_valid,
                    "active_model_invalid_reasons": b_invalid_reasons,
                    "active_model_approved": bool(act_m.approved_for_auto and b_valid) if act_m else False,
                    "candle_count": c_cnt,
                    "open_positions_count": open_cnt,
                    "reasons": b_reasons,
                }
            )

        hb_serialized = [
            {
                "worker_name": h.worker_name,
                "status": h.status,
                "last_heartbeat_at": h.last_heartbeat_at.isoformat(),
                "last_reconciled_at": h.last_reconciled_at.isoformat()
                if h.last_reconciled_at
                else None,
                "last_decision": h.last_decision,
                "cycle_count": h.cycle_count,
                "last_error": h.last_error,
            }
            for h in heartbeats
        ]
        sd_serialized = [
            {
                "id": sd.id,
                "symbol": sd.symbol,
                "decision": sd.decision,
                "size_multiplier": sd.size_multiplier,
                "reasons": list(sd.reasons_json or []),
                "active_stop_losses_preserved": sd.active_stop_losses_preserved,
                "macro_event": sd.macro_event,
                "severe_headlines": sd.severe_headlines_json or [],
                "volatility_metrics": sd.volatility_metrics_json or {},
                "data_freshness": sd.data_freshness_json or {},
                "paused_symbols": list((sd.data_freshness_json or {}).get("paused_symbols") or []),
                "paused_symbol_reasons": dict(
                    (sd.data_freshness_json or {}).get("paused_symbol_reasons") or {}
                ),
                "evaluated_at": sd.evaluated_at.isoformat(),
            }
            for sd in safety_decisions
        ]
        scheduler_jobs = get_scheduler_status(db)

        return {
            "mode": LOCKED_TRADING_MODE,
            "real_money_enabled": REAL_MONEY_ENABLED,
            "real_account_gate": {
                "enabled": bool(real_gate_raw.get("enabled", False)),
                "is_live_ready": bool(real_gate_raw.get("is_live_ready", False)),
                "gates_passed": gates_passed,
                "gates_total": gates_total,
                "kill_switch_triggered": bool(real_gate_raw.get("kill_switch_triggered", False)),
                "status_label": gate_label,
            },
            "why_no_trades": {
                "open_trades_count": sum(1 for t in trades if t.status == "open"),
                "primary_bot_symbol": primary_bot.symbol if primary_bot else None,
                "primary_bot_running": bool(primary_bot.running) if primary_bot else False,
                "primary_bot_mode": primary_bot.execution_mode if primary_bot else "signal_only",
                "primary_bot_kill_switch": bool(primary_bot.kill_switch_triggered) if primary_bot else False,
                "active_model_approved": (
                    bool(model_map[primary_bot.active_model_id].approved_for_auto)
                    if (primary_bot and primary_bot.active_model_id in model_map)
                    else False
                ),
                "safety_decision": latest_safety.decision if latest_safety else "UNSCANNED",
                "safety_reasons": list(latest_safety.reasons_json or []) if latest_safety else [],
                "paused_symbols": paused_syms,
                "last_scan_batch_id": latest_batch_id,
                "last_scan_at": (
                    batch_signals[0].created_at.isoformat()
                    if (batch_signals and batch_signals[0].created_at)
                    else None
                ),
                "last_scan_signals_total": len(batch_signals),
                "skip_counts": skip_counts,
                "top_reasons": why_reasons,
                "per_bot": per_bot_why,
            },
            "futures_max_leverage": FUTURES_MAX_LEVERAGE,
            "alert_email_configured": bool(settings.resend_api_key and settings.alert_email_to),
            "alert_email_to": settings.alert_email_to or None,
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
                    "leverage_mode": b.leverage_mode,
                    "margin_mode": b.margin_mode,
                    "position_mode": b.position_mode,
                    "execution_mode": b.execution_mode,
                    "running": b.running,
                    "kill_switch_triggered": b.kill_switch_triggered,
                    "kill_switch_reason": b.kill_switch_reason,
                    "active_model_id": (
                        b.active_model_id
                        if bot_validity_map.get((b.symbol, b.market_type), (False, []))[0]
                        else None
                    ),
                    "active_model_tag": (
                        model_map[b.active_model_id].version_tag
                        if (
                            b.active_model_id in model_map
                            and bot_validity_map.get((b.symbol, b.market_type), (False, []))[0]
                        )
                        else None
                    ),
                    "active_model_display": (
                        model_map[b.active_model_id].version_tag
                        if (
                            b.active_model_id in model_map
                            and bot_validity_map.get((b.symbol, b.market_type), (False, []))[0]
                        )
                        else "No valid model"
                    ),
                    "active_model_valid": bot_validity_map.get((b.symbol, b.market_type), (False, []))[0],
                    "active_model_invalid_reasons": bot_validity_map.get((b.symbol, b.market_type), (False, []))[1],
                    "active_model_timeframe": (
                        model_map[b.active_model_id].timeframe
                        if b.active_model_id in model_map
                        else None
                    ),
                    "expected_timeframe": _bot_expected_timeframe(b.symbol),
                    "active_model_approved": (
                        bool(model_map[b.active_model_id].approved_for_auto)
                        and bot_validity_map.get((b.symbol, b.market_type), (False, []))[0]
                        if b.active_model_id in model_map
                        else False
                    ),
                    "candle_count": (
                        sum(cnt for (_sk, mt_k), cnt in candle_count_map.items() if mt_k == MARKET_TYPE_FUTURES)
                        if b.symbol in (ALL_MARKET_AI_SYMBOL, SCANNER_BOT_SYMBOL)
                        else candle_count_map.get((b.symbol.upper(), b.market_type), 0)
                    ),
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
                    "selected_leverage": t.selected_leverage or t.leverage,
                    "coin_exchange_max_leverage": t.coin_exchange_max_leverage,
                    "leverage_reason": t.leverage_reason,
                    "margin_mode": t.margin_mode,
                    "side": t.side,
                    "qty": t.qty,
                    "entry_price": t.entry_price,
                    "exit_price": t.exit_price,
                    "stop_loss": t.stop_loss,
                    "take_profit": t.take_profit,
                    "liquidation_price": t.liquidation_price,
                    "stop_order_id": t.stop_order_id,
                    "tp_order_id": getattr(t, "tp_order_id", None),
                    "accounting_status": (
                        "pending"
                        if (
                            t.status == "closed"
                            and (
                                getattr(t, "accounting_status", "reconciled") == "pending"
                                or t.exit_price is None
                                or t.pnl is None
                            )
                        )
                        else getattr(t, "accounting_status", "reconciled")
                    ),
                    "realized_pnl_source": getattr(t, "realized_pnl_source", None),
                    "unproven": any(
                        k in ((t.strategy_name or "").lower())
                        for k in ("experimental", "fallback", "legacy", "test_demo")
                    ),
                    "fee": t.fee,
                    "slippage": t.slippage,
                    "funding_paid": t.funding_paid,
                    "liquidated": t.liquidated,
                    "pnl": t.pnl,
                    "pnl_pct": t.pnl_pct,
                    "status": t.status,
                    "reason": t.reason,
                    "model_version_id": t.model_version_id,
                    "strategy_name": t.strategy_name,
                    "strategy_version": t.strategy_version,
                    "timeframe": t.timeframe,
                    "confidence": t.confidence,
                    "entry_reason": t.entry_reason,
                    "opened_at": t.opened_at.isoformat() if t.opened_at else None,
                    "closed_at": t.closed_at.isoformat() if t.closed_at else None,
                }
                for t in trades
            ],
            "scanner_signals": [
                {
                    "id": s.id,
                    "scan_batch_id": s.scan_batch_id,
                    "symbol": s.symbol,
                    "market_type": s.market_type,
                    "side": s.side,
                    "expected_gross_return": s.expected_gross_return,
                    "expected_net_return": s.expected_net_return,
                    "estimated_cost": s.estimated_cost,
                    "spread_bps": s.spread_bps,
                    "funding_rate_8h": s.funding_rate_8h,
                    "entry_price": s.entry_price,
                    "stop_loss": s.stop_loss,
                    "take_profit": s.take_profit,
                    "max_hold_bars": s.max_hold_bars,
                    "correlation_max": s.correlation_max,
                    "selected_leverage": s.selected_leverage,
                    "coin_exchange_max_leverage": s.coin_exchange_max_leverage,
                    "leverage_reason": s.leverage_reason,
                    "confidence": s.confidence,
                    "mtf_alignment": s.mtf_alignment,
                    "margin_required_usdt": s.margin_required_usdt,
                    "action_taken": s.action_taken,
                    "reason": s.reason,
                    "created_at": s.created_at.isoformat() if s.created_at else None,
                }
                for s in scanner_signals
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
                    "status": (
                        "invalid"
                        if (
                            m.status == "active"
                            and not _evaluate_bot_model_validity(m.symbol, m)[0]
                        )
                        else m.status
                    ),
                    "approved_for_auto": bool(
                        m.approved_for_auto and _evaluate_bot_model_validity(m.symbol, m)[0]
                    ),
                    "valid_for_active": _evaluate_bot_model_validity(m.symbol, m)[0],
                    "invalid_reasons": _evaluate_bot_model_validity(m.symbol, m)[1],
                    "decision_reason": m.decision_reason,
                    "metrics": m.metrics_json,
                    "baseline_comparison": m.baseline_comparison_json,
                    "integrity_audit": (
                        (m.metrics_json or {}).get("integrity_audit")
                        or audit_model_metrics(m.metrics_json, m.val_start, m.val_end)
                    ),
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
                    "delivery_error": a.delivery_error,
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
            "latest_safety_decision": sd_serialized[0] if sd_serialized else None,
            "safety_decisions": sd_serialized,
            "heartbeats": hb_serialized,
            "runtime_heartbeats": hb_serialized,
            "scheduler_jobs": scheduler_jobs,
            "last_hourly_scan_at": (
                hourly_hb.last_heartbeat_at.isoformat() if hourly_hb else None
            ),
            "candle_counts": [
                {
                    "symbol": row.symbol,
                    "market_type": row.market_type,
                    "timeframe": row.timeframe,
                    "count": int(row.candle_count),
                    "latest_close_time": row.latest_close_time.isoformat()
                    if row.latest_close_time
                    else None,
                }
                for row in candle_agg
            ],
        }

    @router.post("/data/backfill")
    def backfill_historical_data(
        body: BackfillRequest = BackfillRequest(),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        """Download initial closed 1h BTCUSDT (futures + spot), funding rates, and top-N futures candles,
        then refresh the Market Safety Filter immediately so stale/missing market data clears."""
        collection = collect_latest_demo_market_data(
            session=db,
            candle_limit=body.limit,
            funding_limit=min(body.limit, 200),
            include_top30=body.include_top30,
            top_n=body.top_n,
            timeframe=body.timeframe,
        )
        decision = DemoTradingSupervisor().run_guarded_scan_cycle(
            session=db,
            symbol="BTCUSDT",
            notify_email=False,
            execute_running_bots=False,
        )
        return {
            "collection": collection,
            "safety_decision": decision.to_dict(),
        }

    @router.get("/account/summary")
    def get_live_account_summary(db: Session = Depends(db_dep)) -> dict[str, object]:
        """Live Binance Demo USD-M Futures & Spot wallet balances + real open risk gauges (demo-only)."""
        return fetch_live_account_summary(db)

    @router.get("/account/reconcile-income")
    def get_demo_income_reconciliation(db: Session = Depends(db_dep)) -> dict[str, object]:
        """Reconcile PostgreSQL demo PnL/fees/funding against Binance Demo /fapi/v1/income history."""
        from app.api.live_market import fetch_demo_income_reconciliation

        return fetch_demo_income_reconciliation(db)

    @router.get("/account/reconcile-income/breakdown")
    def get_demo_income_reconciliation_breakdown(db: Session = Depends(db_dep)) -> dict[str, object]:
        """Return exact symbol-by-symbol, component-by-component, and pending-trade PnL mismatch breakdown."""
        from app.runtime.accounting import reconcile_db_vs_binance_income

        rep = reconcile_db_vs_binance_income(db, alert_on_mismatch=False)
        return {
            "checked_at_utc": rep.get("checked_at_utc"),
            "reconciled": rep.get("reconciled"),
            "tolerance_usdt": rep.get("tolerance_usdt"),
            "net_pnl_diff_usdt": rep.get("net_pnl_diff_usdt"),
            "db_net_pnl_usdt": rep.get("db_net_pnl_usdt"),
            "exchange_net_pnl_usdt": rep.get("exchange_net_pnl_usdt"),
            "db_pending_count": rep.get("db_pending_count"),
            "discrepancy_breakdown": rep.get("discrepancy_breakdown") or {},
        }

    @router.post("/account/backfill-accounting")
    def api_backfill_accounting_now(db: Session = Depends(db_dep)) -> dict[str, object]:
        """Backfill pending closed trades AND audit/repair any closed trades with stale/mark exit prices from Binance Demo history."""
        from app.runtime.accounting import (
            audit_and_repair_closed_trades_from_binance,
            backfill_all_pending_closed_trades,
            reconcile_db_vs_binance_income,
        )

        bf = backfill_all_pending_closed_trades(db)
        rep = audit_and_repair_closed_trades_from_binance(db, apply_repairs=True)
        rec = reconcile_db_vs_binance_income(db, alert_on_mismatch=True)
        return {"backfill": bf, "repair": rep, "reconciliation": rec}

    @router.post("/account/repair-closed-trades")
    def api_repair_closed_trades(
        apply: bool = Query(default=True),
        symbol: str | None = Query(default=None),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        """Audit (apply=false) or repair (apply=true) ALL closed demo trades against actual Binance Demo fills."""
        from app.runtime.accounting import (
            audit_and_repair_closed_trades_from_binance,
            reconcile_db_vs_binance_income,
        )

        rep = audit_and_repair_closed_trades_from_binance(
            db, apply_repairs=apply, symbol_filter=symbol
        )
        rec = reconcile_db_vs_binance_income(db, alert_on_mismatch=False)
        return {"repair": rep, "reconciliation": rec}

    @router.get("/market/symbols")
    def get_live_market_symbols(
        refresh: bool = Query(default=False),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        """All scanned Binance Demo USDT-M perpetual coins enriched with AI scores & leverage."""
        coins = fetch_enriched_market_symbols(db, force_refresh=refresh)
        return {
            "count": len(coins),
            "eligible_count": sum(1 for c in coins if c.get("eligible")),
            "shortlisted_count": sum(1 for c in coins if c.get("shortlisted")),
            "symbols": coins,
        }

    @router.get("/market/ticker/live")
    def get_live_ticker(
        symbol: str = Query(default="BTCUSDT", min_length=3, max_length=24),
        market_type: str = Query(default=MARKET_TYPE_FUTURES),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        """Live Binance Demo ticker (mark/last/index/bid/ask/24h%) or db_fallback with stale flag."""
        try:
            return fetch_live_ticker(db, symbol=symbol, market_type=market_type)
        except (ValueError, SafetyViolationError) as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    @router.get("/market/candles/live")
    def get_live_candles(
        symbol: str = Query(default="BTCUSDT", min_length=3, max_length=24),
        market_type: str = Query(default=MARKET_TYPE_FUTURES),
        timeframe: str = Query(default="1h"),
        limit: int = Query(default=1000, ge=20, le=1500),
        end_time: int | None = Query(default=None, alias="endTime", ge=1),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        """Closed candles + live forming candle from Binance Demo, with endTime pagination (never written to DB)."""
        try:
            return fetch_live_candles_with_forming(
                db,
                symbol=symbol,
                market_type=market_type,
                timeframe=timeframe,
                limit=limit,
                end_time_ms=end_time,
            )
        except (ValueError, SafetyViolationError) as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    @router.get("/performance/models")
    def api_performance_models(
        range_key: str = Query(default="30d", alias="range"),
        from_date: str | None = Query(default=None, alias="from"),
        to_date: str | None = Query(default=None, alias="to"),
        account_env: str = Query(default="demo"),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        """AI Model Performance analytics over preset or custom date window (demo vs real isolated)."""
        try:
            return get_model_performance(
                db,
                range_key=range_key,
                from_str=from_date,
                to_str=to_date,
                account_env=account_env,
            )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    @router.get("/performance/bots")
    def api_performance_bots(
        range_key: str = Query(default="30d", alias="range"),
        from_date: str | None = Query(default=None, alias="from"),
        to_date: str | None = Query(default=None, alias="to"),
        account_env: str = Query(default="demo"),
        bot_id: str | None = Query(default=None),
        mode: str = Query(default="all"),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        """AI Bot Performance analytics (equity/drawdown, PnL net of costs, leverage, per-bot breakdown)."""
        try:
            return get_bot_performance(
                db,
                range_key=range_key,
                from_str=from_date,
                to_str=to_date,
                account_env=account_env,
                bot_id=bot_id,
                mode=mode,
            )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    @router.get("/reports/profit")
    def api_profit_report(
        range_key: str = Query(default="30d", alias="range"),
        from_date: str | None = Query(default=None, alias="from"),
        to_date: str | None = Query(default=None, alias="to"),
        account_env: str = Query(default="demo"),
        bot: str | None = Query(default=None),
        strategy: str | None = Query(default=None),
        coin: str | None = Query(default=None),
        direction: str | None = Query(default="all"),
        current_user: Any = Depends(auth_dep),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        """Detailed profit report (TP/SL/Early Exit/Manual Close breakdown + equity curve)."""
        try:
            return get_profit_report(
                db,
                range_key=range_key,
                from_str=from_date,
                to_str=to_date,
                account_env=account_env,
                bot_id=bot,
                strategy=strategy,
                coin=coin,
                direction=direction,
                owner_user_id=getattr(current_user, "id", None),
                is_admin=(getattr(current_user, "role", "admin") == "admin"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    @router.get("/reports/profit/csv")
    def api_profit_report_csv(
        range_key: str = Query(default="30d", alias="range"),
        from_date: str | None = Query(default=None, alias="from"),
        to_date: str | None = Query(default=None, alias="to"),
        account_env: str = Query(default="demo"),
        bot: str | None = Query(default=None),
        strategy: str | None = Query(default=None),
        coin: str | None = Query(default=None),
        direction: str | None = Query(default="all"),
        current_user: Any = Depends(auth_dep),
        db: Session = Depends(db_dep),
    ) -> Response:
        """Export filtered profit report trades as CSV."""
        try:
            rep = get_profit_report(
                db,
                range_key=range_key,
                from_str=from_date,
                to_str=to_date,
                account_env=account_env,
                bot_id=bot,
                strategy=strategy,
                coin=coin,
                direction=direction,
                owner_user_id=getattr(current_user, "id", None),
                is_admin=(getattr(current_user, "role", "admin") == "admin"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        csv_body = render_profit_report_csv(rep)
        return Response(
            content=csv_body,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="aegisquant_profit_report.csv"'},
        )

    @router.get("/health/preflight")
    def api_health_preflight(db: Session = Depends(db_dep)) -> dict[str, object]:
        """Run all 12 system health preflight checks on demand."""
        return run_system_preflight(db, notify_on_critical=False)

    @router.post("/health/preflight/run")
    def api_health_preflight_run(db: Session = Depends(db_dep)) -> dict[str, object]:
        """Run all 12 preflight checks and send critical alert if any critical check fails."""
        return run_system_preflight(db, notify_on_critical=True)

    @router.post("/early-exit/backtest-compare")
    def api_early_exit_backtest_compare(
        symbol: str = Query(default="BTCUSDT"),
        timeframe: str = Query(default="1h"),
        max_hold_bars: int = Query(default=24, ge=4, le=168),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        """Compare cost-inclusive backtest WITH vs WITHOUT early exit on stored closed candles."""
        from app.backtest.engine import BacktestConfig
        from app.collector.service import load_candles_df, load_funding_rates_df
        from app.indicators.engine import compute_indicators
        from app.risk.early_exit import compare_backtest_with_and_without_early_exit

        df = load_candles_df(db, symbol.upper().strip(), MARKET_TYPE_FUTURES, timeframe)
        if len(df) < 100:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Need >= 100 closed {timeframe} candles for {symbol}; got {len(df)}.",
            )
        ind = compute_indicators(df)
        sigs = (ind["ema_20"] > ind["ema_50"]).astype(int) - (ind["ema_20"] < ind["ema_50"]).astype(int)
        fr = load_funding_rates_df(db, symbol.upper().strip())
        cfg = BacktestConfig(symbol=symbol.upper().strip(), market_type=MARKET_TYPE_FUTURES, leverage=2)
        return compare_backtest_with_and_without_early_exit(
            df, sigs, cfg, funding_df=fr, max_hold_bars=max_hold_bars
        )

    @router.get("/positions/live")
    def get_live_positions(db: Session = Depends(db_dep)) -> dict[str, object]:
        """Reconciled open demo positions (DB + live Binance Demo) with mark price, PnL, ROI%, SL distance."""
        positions = fetch_live_positions(db)
        total_unrealized = sum(float(p["unrealized_pnl_usdt"]) for p in positions)
        total_margin = sum(float(p["margin_used_usdt"]) for p in positions)
        return {
            "count": len(positions),
            "exchange_only_count": sum(1 for p in positions if p.get("source") == "exchange_only"),
            "total_unrealized_pnl_usdt": round(total_unrealized, 4),
            "total_margin_used_usdt": round(total_margin, 4),
            "positions": positions,
        }

    @router.post("/positions/reconcile")
    def api_reconcile_positions_now(db: Session = Depends(db_dep)) -> dict[str, object]:
        """Manually reconcile PostgreSQL open demo trades against live Binance Demo Futures positions."""
        invalidate_live_market_caches()
        report = DemoTradingSupervisor().startup_reconcile(
            session=db, market_type=MARKET_TYPE_FUTURES
        )
        invalidate_live_market_caches()
        positions = fetch_live_positions(db)
        return {
            "closed_in_db": report.closed_in_db,
            "imported_from_exchange": report.imported_from_exchange,
            "stops_verified": report.stops_verified,
            "stops_reattached": report.stops_reattached,
            "fail_closed_positions": report.fail_closed_positions,
            "warnings": report.warnings,
            "leverage_synced": report.leverage_synced,
            "cancelled_orphan_orders": report.cancelled_orphan_orders,
            "open_positions_count": len(positions),
            "positions": positions,
        }

    @router.post("/positions/audit-orders")
    def api_audit_exchange_orders(
        cancel_confirmed_orphans: bool = Query(default=True),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        """Verify every open Binance Demo position has exactly 1 SL and 1 TP; cancel ONLY confirmed orphans."""
        from app.api.live_market import audit_demo_exchange_orders

        return audit_demo_exchange_orders(db, cancel_confirmed_orphans=cancel_confirmed_orphans)

    @router.post("/positions/test-demo-trade")
    def api_open_test_demo_trade(db: Session = Depends(db_dep)) -> dict[str, object]:
        """Open smallest allowed BTCUSDT USDT-M Futures LONG order at 1x isolated with SL & TP (DEMO ONLY)."""
        try:
            return open_test_demo_trade(db)
        except (PermissionError, ValueError) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except StopLossPlacementFailedError as exc:
            safe_msg = redact_text(str(exc))
            record_system_log(db, "CRITICAL", "positions", f"Test demo trade fail-closed: {safe_msg}")
            dispatch_alert(db, "CRITICAL", "test_demo_trade_fail_close", safe_msg)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Stop-loss safety check failed and position was fail-closed: {safe_msg}",
            ) from exc
        except (SafetyViolationError, RuntimeError) as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=redact_text(str(exc))
            ) from exc
        except Exception as exc:
            safe_msg = redact_text(str(exc))
            record_system_log(db, "ERROR", "positions", f"Test demo trade exchange error: {safe_msg}")
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Binance Demo order failed (no unguarded position left open): {safe_msg}",
            ) from exc

    @router.post("/positions/{symbol}/{market_type}/close")
    def api_manual_close_position(
        symbol: str,
        market_type: str,
        body: ManualCloseRequest = ManualCloseRequest(),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        """Manual emergency close for an open demo position (audit log + alert)."""
        try:
            return close_open_demo_position(db, symbol=symbol, market_type=market_type, reason=body.reason)
        except LookupError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except SafetyViolationError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        except Exception as exc:
            safe_msg = redact_text(str(exc))
            record_system_log(db, "ERROR", "positions", f"Manual close error ({symbol}/{market_type}): {safe_msg}")
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Failed to close demo position: {safe_msg}",
            ) from exc

    @router.post("/scanner/run-now")
    def api_run_all_coin_ai_scan(
        body: RunAiScanRequest = RunAiScanRequest(),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        """Trigger an immediate two-stage ALL-COIN AI scan + dynamic leverage calculation."""
        return run_all_market_ai_scan(
            session=db,
            collect_candles=body.collect_candles,
            shortlist_n=body.shortlist_n,
            candle_limit=body.candle_limit,
            timeframe=body.timeframe,
        )

    @router.get("/real-account/status")
    def api_get_real_account_status(db: Session = Depends(db_dep)) -> dict[str, object]:
        """Return Real Account (OFF by default) 6-point eligibility gate status & hard caps."""
        return evaluate_real_account_eligibility(db)

    @router.post("/real-account/enable")
    def api_enable_real_account(
        body: RealAccountEnableRequest,
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        """Enable Real Account ONLY if all 6 mandatory gates pass & confirmation phrase matches."""
        try:
            return enable_real_account(
                db,
                confirm_phrase=body.confirm_phrase,
                confirmed_by=get_settings().admin_username or "admin",
            )
        except SafetyViolationError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    @router.post("/real-account/disable")
    def api_disable_real_account(db: Session = Depends(db_dep)) -> dict[str, object]:
        """Immediately disable Real Account."""
        return disable_real_account(db, actor=get_settings().admin_username or "admin")

    @router.post("/real-account/kill-switch")
    def api_real_kill_switch(
        body: KillSwitchRequest = KillSwitchRequest(reason="manual_real_kill_switch"),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        state = trigger_real_kill_switch(
            db, reason=body.reason, actor=get_settings().admin_username or "admin"
        )
        return {
            "enabled": state.enabled,
            "kill_switch_triggered": state.kill_switch_triggered,
            "kill_switch_reason": state.kill_switch_reason,
        }

    @router.post("/real-account/kill-switch/reset")
    def api_reset_real_kill_switch(db: Session = Depends(db_dep)) -> dict[str, object]:
        state = reset_real_kill_switch(db, actor=get_settings().admin_username or "admin")
        return {
            "enabled": state.enabled,
            "kill_switch_triggered": state.kill_switch_triggered,
        }

    @router.get("/settings/trading")
    def api_get_trading_settings(db: Session = Depends(db_dep)) -> dict[str, object]:
        """Return active Trading Settings (Conservative default), presets, hard limits, and history."""
        row = get_or_create_trading_settings(db)
        return {
            "settings": serialize_trading_settings(row),
            "presets": list(TRADING_PRESETS.values()),
            "hard_limits": HARD_SAFETY_LIMITS,
            "history": list_trading_settings_history(db, limit=50),
        }

    @router.put("/settings/trading")
    def api_update_trading_settings(
        body: TradingSettingsUpdateRequest,
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        """Validate and save Trading Settings (DEMO ONLY; applies to NEW trades only)."""
        try:
            payload = body.model_dump(exclude={"note", "confirm_aggressive"})
            row, hist = update_trading_settings(
                db,
                payload=payload,
                changed_by=get_settings().admin_username or "admin",
                note=body.note,
                confirm_aggressive=body.confirm_aggressive,
            )
        except (SafetyViolationError, ValueError) as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return {
            "settings": serialize_trading_settings(row),
            "history_entry": {
                "id": hist.id,
                "changed_by": hist.changed_by,
                "preset_name": hist.preset_name,
                "diff_summary": hist.diff_summary,
                "note": hist.note,
                "changed_at": hist.changed_at.isoformat() if hist.changed_at else None,
            },
        }

    @router.post("/settings/trading/preview")
    def api_preview_trading_settings(
        body: TradingSettingsPreviewRequest,
    ) -> dict[str, object]:
        """Dry-run trade safety preview: shows leverage, margin, max loss, SL/TP, and liquidation price."""
        try:
            return preview_trade_with_settings(
                settings_payload=body.settings.model_dump(exclude={"note"}),
                symbol=body.symbol,
                side=body.side,
                entry_price=body.entry_price,
                atr_pct=body.atr_pct,
                account_equity=body.account_equity,
                safety_filter_decision=body.safety_filter_decision,
                coin_exchange_max_leverage=body.coin_exchange_max_leverage,
                mmr=body.mmr,
            )
        except (SafetyViolationError, ValueError) as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    @router.get("/settings/trading/history")
    def api_get_trading_settings_history(
        limit: int = Query(default=50, ge=1, le=200),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        """Return immutable audit log of all Trading Settings changes."""
        return {"history": list_trading_settings_history(db, limit=limit)}

    @router.post("/models/train-now")
    def train_and_validate_model_now(
        body: TrainNowRequest = TrainNowRequest(),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        """Run purged walk-forward LightGBM training & unseen-data evaluation on demand."""
        sym_u = body.symbol.upper().strip()
        resolved_tf = body.timeframe or _bot_expected_timeframe(sym_u)
        try:
            if sym_u == ALL_MARKET_AI_SYMBOL:
                mv = train_universal_cross_coin_model(
                    session=db,
                    timeframe=resolved_tf,
                )
            else:
                mv = retrain_and_maybe_promote(
                    session=db,
                    symbol=sym_u,
                    market_type=body.market_type,
                    timeframe=resolved_tf,
                )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

        record_system_log(
            db,
            "INFO",
            "retraining",
            (
                f"On-demand training finished for {mv.symbol}/{mv.market_type}: "
                f"version={mv.version_tag} status={mv.status} approved={mv.approved_for_auto}"
            ),
        )
        return {
            "id": mv.id,
            "symbol": mv.symbol,
            "market_type": mv.market_type,
            "timeframe": mv.timeframe,
            "version_tag": mv.version_tag,
            "status": mv.status,
            "approved_for_auto": mv.approved_for_auto,
            "decision_reason": mv.decision_reason,
            "metrics": mv.metrics_json,
            "baseline_comparison": mv.baseline_comparison_json,
        }

    @router.post("/models/train-all")
    def train_and_evaluate_all_bots_now(db: Session = Depends(db_dep)) -> dict[str, object]:
        """Train & evaluate ALL 5 bots honestly (ALL_MARKET_AI, BTC fut/spot, SCANNER_TOP30, XAUUSD).
        Never fakes a model when closed candles are missing."""
        results = train_and_evaluate_all_bots(db)
        return {"count": len(results), "results": results}

    # --- Fast Async Background Jobs (respond < 50ms with live progress & double-click dedup) ---
    @router.get("/jobs")
    def api_list_background_jobs(
        limit: int = Query(default=20, ge=1, le=50),
    ) -> dict[str, object]:
        from app.runtime.jobs import list_jobs

        items = list_jobs(limit=limit)
        return {"count": len(items), "jobs": items}

    @router.get("/jobs/{job_id}")
    def api_get_background_job(job_id: str) -> dict[str, object]:
        from app.runtime.jobs import get_job

        job = get_job(job_id)
        if job is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found.")
        return job

    def _run_with_fresh_session(db: Session, fn):
        from sqlalchemy.orm import Session as _SASession

        bind = db.get_bind()
        with _SASession(bind=bind) as bg_db:
            return fn(bg_db)

    @router.post("/jobs/backfill")
    def api_start_backfill_job(
        body: BackfillRequest = BackfillRequest(),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        from app.runtime.jobs import start_background_job

        bind = db.get_bind()

        def _runner(progress):
            from sqlalchemy.orm import Session as _SASession

            progress(15, f"Downloading closed {body.timeframe} BTCUSDT & top-{body.top_n} candles...")
            with _SASession(bind=bind) as bg_db:
                collection = collect_latest_demo_market_data(
                    session=bg_db,
                    candle_limit=body.limit,
                    funding_limit=min(body.limit, 200),
                    include_top30=body.include_top30,
                    top_n=body.top_n,
                    timeframe=body.timeframe,
                )
                progress(80, "Refreshing Market Safety Filter...")
                decision = DemoTradingSupervisor().run_guarded_scan_cycle(
                    session=bg_db,
                    symbol="BTCUSDT",
                    notify_email=False,
                    execute_running_bots=False,
                )
                return {"collection": collection, "safety_decision": decision.to_dict()}

        return start_background_job(
            kind="backfill",
            label=f"Backfill {body.timeframe} data (top {body.top_n})",
            runner=_runner,
            on_complete=invalidate_live_market_caches,
        )

    @router.post("/jobs/train-now")
    def api_start_train_now_job(
        body: TrainNowRequest = TrainNowRequest(),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        from app.runtime.jobs import start_background_job

        bind = db.get_bind()
        sym_u = body.symbol.upper().strip()
        resolved_tf = body.timeframe or _bot_expected_timeframe(sym_u)

        def _runner(progress):
            from sqlalchemy.orm import Session as _SASession

            progress(20, f"Training {sym_u} ({resolved_tf}) with purged walk-forward validation...")
            with _SASession(bind=bind) as bg_db:
                if sym_u == ALL_MARKET_AI_SYMBOL:
                    mv = train_universal_cross_coin_model(session=bg_db, timeframe=resolved_tf)
                else:
                    mv = retrain_and_maybe_promote(
                        session=bg_db,
                        symbol=sym_u,
                        market_type=body.market_type,
                        timeframe=resolved_tf,
                    )
                progress(90, "Logging validation outcome...")
                record_system_log(
                    bg_db,
                    "INFO",
                    "retraining",
                    f"Background training finished for {mv.symbol}/{mv.market_type}: "
                    f"version={mv.version_tag} status={mv.status} approved={mv.approved_for_auto}",
                )
                return {
                    "id": mv.id,
                    "symbol": mv.symbol,
                    "market_type": mv.market_type,
                    "timeframe": mv.timeframe,
                    "version_tag": mv.version_tag,
                    "status": mv.status,
                    "approved_for_auto": mv.approved_for_auto,
                    "decision_reason": mv.decision_reason,
                }

        return start_background_job(
            kind=f"train_{sym_u.lower()}",
            label=f"Train {sym_u} ({resolved_tf})",
            runner=_runner,
        )

    @router.post("/jobs/train-all")
    def api_start_train_all_job(db: Session = Depends(db_dep)) -> dict[str, object]:
        from app.runtime.jobs import start_background_job

        bind = db.get_bind()

        def _runner(progress):
            from sqlalchemy.orm import Session as _SASession

            progress(15, "Training & validating all bots (ALL_MARKET_AI, BTC fut/spot, SCANNER_TOP30, XAUUSD)...")
            with _SASession(bind=bind) as bg_db:
                results = train_and_evaluate_all_bots(bg_db)
                progress(95, "Finalizing model audit reports...")
                return {"count": len(results), "results": results}

        return start_background_job(
            kind="train_all",
            label="Train & Validate All Bots",
            runner=_runner,
        )

    @router.post("/jobs/scan-now")
    def api_start_scan_now_job(
        body: RunAiScanRequest = RunAiScanRequest(),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        from app.runtime.jobs import start_background_job

        bind = db.get_bind()

        def _runner(progress):
            from sqlalchemy.orm import Session as _SASession

            progress(20, f"Screening all USDT-M perpetuals & scoring top {body.shortlist_n}...")
            with _SASession(bind=bind) as bg_db:
                res = run_all_market_ai_scan(
                    session=bg_db,
                    collect_candles=body.collect_candles,
                    shortlist_n=body.shortlist_n,
                    candle_limit=body.candle_limit,
                    timeframe=body.timeframe,
                )
                progress(95, "Finalizing scan results...")
                return res

        return start_background_job(
            kind="scan_now",
            label=f"All-Coin AI Scan (top {body.shortlist_n})",
            runner=_runner,
            on_complete=invalidate_live_market_caches,
        )

    @router.post("/safety-filter/evaluate")
    def run_safety_filter_scan(
        symbol: str = Query(default="BTCUSDT"),
        market_type: str = Query(default=MARKET_TYPE_FUTURES),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        """Run Market Safety Filter (RSS news + US macro calendar + volatility + freshness)."""
        now = datetime.now(timezone.utc)
        latest_candle = db.scalar(
            select(Candle)
            .where(Candle.symbol == symbol.upper(), Candle.market_type == market_type)
            .order_by(Candle.close_time.desc())
        )
        news_snap = fetch_untrusted_news_snapshot(now_utc=now)
        incident_reg = load_incident_first_seen_from_db(db)
        decision = evaluate_market_safety(
            now_utc=now,
            latest_candle_close_utc=latest_candle.close_time if latest_candle else None,
            news_snapshot=news_snap,
            incident_first_seen=incident_reg,
        )
        row = persist_and_notify_safety_decision(
            db, decision, symbol=symbol.upper(), notify_email=True
        )
        return {
            "id": row.id,
            **decision.to_dict(),
        }

    @router.post("/alerts/test")
    def send_test_alert(db: Session = Depends(db_dep)) -> dict[str, object]:
        """Trigger a test alert via Resend HTTPS Email API (and optional webhook)."""
        settings = get_settings()
        alert = dispatch_alert(
            db,
            severity="INFO",
            category="test_alert",
            message=(
                "Test alert triggered from the DEMO-ONLY Algorithmic Trading Platform dashboard. "
                "Real-money execution is permanently disabled."
            ),
            bypass_rate_limit=True,
        )
        record_system_log(
            db,
            "INFO" if alert.delivered else "WARNING",
            "alerts",
            f"Test alert result (delivered={alert.delivered}, error={alert.delivery_error or 'none'})",
        )
        return {
            "id": alert.id,
            "delivered": alert.delivered,
            "delivery_error": alert.delivery_error,
            "email_configured": bool(settings.resend_api_key and settings.alert_email_to),
            "recipient": settings.alert_email_to or None,
        }

    @router.post("/reports/daily/send")
    def trigger_daily_report_email(db: Session = Depends(db_dep)) -> dict[str, object]:
        """Trigger the daily summary email immediately (same format as 20:00 Asia/Colombo schedule)."""
        res = send_daily_summary_email(db)
        return {
            "alert_id": res["alert_id"],
            "subject": res["subject"],
            "delivered": res["delivered"],
            "delivery_error": res["delivery_error"],
            "recipient": res["recipient"],
            "trade_count_24h": res["summary"]["trade_count_24h"],
            "net_pnl_after_fees": res["summary"]["net_pnl_after_fees"],
        }

    @router.get("/scanner/universe")
    def get_scanner_universe(
        top_n: int = Query(default=30, ge=1, le=50),
        min_listing_age_days: int = Query(default=90, ge=1, le=1000),
        max_spread_bps: float = Query(default=10.0, gt=0.0, le=100.0),
    ) -> dict[str, object]:
        """Fetch live filtered Top-N USDT-M perpetual universe from demo-fapi.binance.com."""
        coins = fetch_top_usdtm_perpetuals(
            top_n=top_n,
            min_listing_age_days=min_listing_age_days,
            max_spread_bps=max_spread_bps,
        )
        return {
            "count": len(coins),
            "coins": [
                {
                    "symbol": c.symbol,
                    "quote_volume_24h": round(c.quote_volume_24h, 2),
                    "spread_bps": round(c.spread_bps, 4),
                    "funding_rate_8h": c.funding_rate_8h,
                    "onboard_date_utc": c.onboard_date_utc.isoformat(),
                    "last_price": c.last_price,
                }
                for c in coins
            ],
        }

    @router.post("/bots/{symbol}/{market_type}/execution-mode")
    def update_execution_mode(
        symbol: str,
        market_type: str,
        body: ExecutionModeUpdateRequest,
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        try:
            state = get_or_create_bot_state(db, symbol, market_type)
            _verify_auto_model_approval(db, state, body.execution_mode)
        except SafetyViolationError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

        if (
            body.execution_mode == "experimental_demo_auto"
            and state.execution_mode != "experimental_demo_auto"
            and not body.confirm_experimental
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Enabling Experimental Demo Auto on {state.symbol}/{state.market_type} requires "
                    "explicit per-bot confirmation (confirm_experimental=true). "
                    "Default mode is signal_only."
                ),
            )

        state.execution_mode = body.execution_mode
        state.updated_at = datetime.now(timezone.utc)
        db.commit()
        record_system_log(
            db,
            "WARNING" if body.execution_mode in (EXECUTION_MODE_AUTO_DEMO, "experimental_demo_auto") else "INFO",
            "dashboard",
            f"Execution mode for {state.symbol}/{state.market_type} set to {state.execution_mode}",
        )
        return {
            "symbol": state.symbol,
            "market_type": state.market_type,
            "execution_mode": state.execution_mode,
        }

    @router.post("/bots/{symbol}/{market_type}/start")
    def start_bot(symbol: str, market_type: str, db: Session = Depends(db_dep)) -> dict[str, object]:
        try:
            state = get_or_create_bot_state(db, symbol, market_type)
            _verify_auto_model_approval(db, state, state.execution_mode)
        except SafetyViolationError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

        if state.kill_switch_triggered:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot start bot while kill switch is active: {state.kill_switch_reason}",
            )

        # Block starting any bot with 0 candles (e.g. XAUUSD without MT5 data)!
        if state.symbol in (ALL_MARKET_AI_SYMBOL, SCANNER_BOT_SYMBOL):
            candle_cnt = int(
                db.scalar(
                    select(func.count(Candle.open_time)).where(
                        Candle.market_type == MARKET_TYPE_FUTURES
                    )
                )
                or 0
            )
        else:
            candle_cnt = int(
                db.scalar(
                    select(func.count(Candle.open_time)).where(
                        Candle.symbol == state.symbol,
                        Candle.market_type == state.market_type,
                    )
                )
                or 0
            )
        if candle_cnt <= 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Cannot start {state.symbol}/{state.market_type}: 0 closed candles stored. "
                    + (
                        "Connect MT5 Demo EA to upload XAUUSD data first."
                        if state.market_type == MARKET_TYPE_MT5_DEMO
                        else "Run Backfill Data first."
                    )
                ),
            )

        state.running = True
        state.updated_at = datetime.now(timezone.utc)
        db.commit()
        return {
            "symbol": state.symbol,
            "market_type": state.market_type,
            "execution_mode": state.execution_mode,
            "running": True,
            "candle_count": candle_cnt,
        }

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
            assert_market_config(
                state.market_type, body.leverage, state.margin_mode, state.position_mode
            )
            if body.leverage_mode is not None:
                assert_leverage_mode_allowed(state.market_type, body.leverage_mode)
        except SafetyViolationError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

        state.leverage = body.leverage
        if body.leverage_mode is not None:
            state.leverage_mode = body.leverage_mode
        state.updated_at = datetime.now(timezone.utc)
        db.commit()
        return {
            "symbol": state.symbol,
            "market_type": state.market_type,
            "leverage": state.leverage,
            "leverage_mode": state.leverage_mode,
        }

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

    @router.get("/strategies")
    def list_strategies() -> dict[str, object]:
        """List all one-file auto-discovered trading strategies."""
        from app.strategies.base import discover_strategies

        strats = discover_strategies()
        return {
            "count": len(strats),
            "strategies": [s.metadata() for s in strats.values()],
        }

    @router.post("/strategies/evaluate")
    def evaluate_strategy_lab(
        symbol: str = Query(default="BTCUSDT"),
        market_type: str = Query(default=MARKET_TYPE_FUTURES),
        timeframe: str = Query(default="30m"),
        use_real_public_history: bool = Query(default=True),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        """Run Strategy Lab across all registered strategies using real public Binance history
        (read-only) with walk-forward purge gap, multiple-testing deflated Sharpe, locked final
        holdout (used once), and honest 'No valid strategy' fallback."""
        import pandas as pd

        from app.backtest.engine import BacktestConfig
        from app.collector.real_market_history import fetch_real_public_market_klines
        from app.strategies.lab import run_strategy_lab

        sym = symbol.upper().strip()
        candles_df: pd.DataFrame | None = None
        data_source = "db_closed_candles"
        if use_real_public_history:
            try:
                recs = fetch_real_public_market_klines(
                    sym, market_type=market_type, timeframe=timeframe, limit=1000
                )
                if len(recs) >= 180:
                    candles_df = pd.DataFrame(
                        [
                            {
                                "open_time": r.open_time,
                                "close_time": r.close_time,
                                "open": r.open,
                                "high": r.high,
                                "low": r.low,
                                "close": r.close,
                                "volume": r.volume,
                            }
                            for r in recs
                        ]
                    )
                    data_source = "binance_real_public_history"
            except Exception:
                candles_df = None

        if candles_df is None or len(candles_df) < 180:
            rows = db.scalars(
                select(Candle)
                .where(
                    Candle.symbol == sym,
                    Candle.market_type == market_type,
                    Candle.timeframe == timeframe,
                )
                .order_by(Candle.open_time.asc())
            ).all()
            if len(rows) < 180:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Need >= 180 closed {timeframe} candles for {sym}; got {len(rows)}.",
                )
            candles_df = pd.DataFrame(
                [
                    {
                        "open_time": r.open_time,
                        "close_time": r.close_time,
                        "open": r.open,
                        "high": r.high,
                        "low": r.low,
                        "close": r.close,
                        "volume": r.volume,
                    }
                    for r in rows
                ]
            )

        cfg = BacktestConfig(symbol=sym, market_type=market_type, leverage=2)
        report = run_strategy_lab(candles_df, config=cfg)
        report["symbol"] = sym
        report["market_type"] = market_type
        report["timeframe"] = timeframe
        report["data_source"] = data_source
        return report

    def _serialize_signal(s: Any, provider_name: str) -> dict[str, object]:
        return {
            "id": s.id,
            "provider_id": s.provider_id,
            "provider_name": provider_name,
            "symbol": s.symbol,
            "direction": s.direction,
            "entry_price": s.entry_price,
            "stop_loss": s.stop_loss,
            "targets": list(s.targets_json or []),
            "leverage": s.leverage,
            "status": s.status,
            "reject_reason": s.reject_reason,
            "strategy_agreement": s.strategy_agreement,
            "strategy_reason": s.strategy_reason,
            "paper_exit_price": s.paper_exit_price,
            "paper_net_pnl_pct": s.paper_net_pnl_pct,
            "created_at": s.created_at.isoformat() if s.created_at else None,
            "closed_at": s.closed_at.isoformat() if s.closed_at else None,
        }

    @router.post("/signals/parse-and-track")
    def api_parse_and_track_signal(
        body: ParseSignalRequest,
        current_user: Any = Depends(auth_dep),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        from app.db.models import SignalProvider
        from app.signals.service import ingest_and_paper_track_signal

        sig = ingest_and_paper_track_signal(
            db,
            raw_text=body.raw_text,
            source=body.source,
            reference_price=body.reference_price,
            is_liquid_coin=body.is_liquid_coin,
            owner_user_id=getattr(current_user, "id", None),
        )
        prov = db.get(SignalProvider, sig.provider_id)
        return _serialize_signal(sig, prov.name if prov else body.source)

    @router.get("/signals")
    def api_list_signals(
        limit: int = Query(default=100, ge=1, le=500),
        current_user: Any = Depends(auth_dep),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        from app.db.models import ExternalSignal, SignalProvider

        stmt = select(ExternalSignal).order_by(ExternalSignal.created_at.desc()).limit(limit)
        if getattr(current_user, "role", "admin") != "admin" and getattr(current_user, "id", None) is not None:
            stmt = stmt.where(ExternalSignal.owner_user_id == int(current_user.id))
        rows = db.scalars(stmt).all()
        provs = {p.id: p.name for p in db.scalars(select(SignalProvider)).all()}
        return {
            "count": len(rows),
            "signals": [_serialize_signal(r, provs.get(r.provider_id, "unknown")) for r in rows],
        }

    @router.get("/signals/providers")
    def api_list_signal_providers(db: Session = Depends(db_dep)) -> dict[str, object]:
        from app.db.models import SignalProvider
        from app.signals.service import MIN_PROVIDER_TRACKED_SIGNALS_FOR_AUTO

        provs = db.scalars(
            select(SignalProvider).order_by(SignalProvider.net_pnl_after_fees.desc())
        ).all()
        return {
            "min_signals_required_for_auto": MIN_PROVIDER_TRACKED_SIGNALS_FOR_AUTO,
            "providers": [
                {
                    "id": p.id,
                    "name": p.name,
                    "channel_id": p.channel_id,
                    "total_signals": p.total_signals,
                    "closed_signals": p.closed_signals,
                    "wins": p.wins,
                    "win_rate": round(p.wins / p.closed_signals, 4) if p.closed_signals > 0 else 0.0,
                    "net_pnl_after_fees": round(float(p.net_pnl_after_fees or 0.0), 6),
                    "auto_trade_eligible": bool(
                        p.closed_signals >= MIN_PROVIDER_TRACKED_SIGNALS_FOR_AUTO
                        and float(p.net_pnl_after_fees or 0.0) > 0.0
                    ),
                    "auto_trade_enabled": bool(p.auto_trade_enabled),
                    "updated_at": p.updated_at.isoformat() if p.updated_at else None,
                }
                for p in provs
            ],
        }

    @router.post("/signals/{signal_id}/close-paper")
    def api_close_paper_signal(
        signal_id: int,
        body: ClosePaperSignalRequest,
        current_user: Any = Depends(auth_dep),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        from app.db.models import ExternalSignal, SignalProvider
        from app.signals.service import close_paper_signal

        target = db.get(ExternalSignal, signal_id)
        if target is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Signal not found.")
        if (
            getattr(current_user, "role", "admin") != "admin"
            and target.owner_user_id != getattr(current_user, "id", None)
        ):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized for this signal.")

        try:
            sig = close_paper_signal(db, signal_id, exit_price=body.exit_price)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        prov = db.get(SignalProvider, sig.provider_id)
        return _serialize_signal(sig, prov.name if prov else "unknown")

    @router.post("/signals/providers/{provider_id}/auto-trade")
    def api_toggle_provider_auto_trade(
        provider_id: int, body: ProviderAutoTradeRequest, db: Session = Depends(db_dep)
    ) -> dict[str, object]:
        from app.signals.service import set_provider_auto_trade

        try:
            prov = set_provider_auto_trade(db, provider_id, enabled=body.enabled)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except SafetyViolationError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        return {
            "id": prov.id,
            "name": prov.name,
            "closed_signals": prov.closed_signals,
            "net_pnl_after_fees": prov.net_pnl_after_fees,
            "auto_trade_enabled": prov.auto_trade_enabled,
        }

    return router
