"""AI Model Performance & AI Bot Performance analytics with preset & custom date-range filtering.

PAPER / DEMO ONLY safety locks preserved; strictly separates account_env ('demo' vs 'real').
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.live_market import fetch_demo_mark_prices
from app.db.models import (
    Alert,
    BotState,
    EquitySnapshot,
    MarketSafetyDecision,
    ModelVersion,
    Trade,
    TradingSettings,
)
from app.safety import ACCOUNT_ENV_DEMO, ACCOUNT_ENV_REAL
from app.scanner.all_coin import (
    ALL_MARKET_AI_SYMBOL,
    ALL_MARKET_AI_TIMEFRAME,
    is_model_valid_for_active,
)

VALID_ACCOUNT_ENVS: frozenset[str] = frozenset({ACCOUNT_ENV_DEMO, ACCOUNT_ENV_REAL})

PRESET_RANGE_DAYS: dict[str, int] = {
    "1d": 1,
    "3d": 3,
    "7d": 7,
    "14d": 14,
    "30d": 30,
    "45d": 45,
    "60d": 60,
    "90d": 90,
}
MAX_CUSTOM_RANGE_DAYS = 366
VALID_BOT_MODES: frozenset[str] = frozenset({"all", "approved", "experimental"})


def _ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _parse_iso_bound(raw: str, *, is_end: bool) -> datetime:
    s = raw.strip()
    if not s:
        raise ValueError("Date bound cannot be empty.")
    # Date-only format YYYY-MM-DD -> expand end bound to inclusive end of UTC day.
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        try:
            d = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError as exc:
            raise ValueError(f"Invalid date format {raw!r}; expected YYYY-MM-DD or ISO-8601.") from exc
        if is_end:
            return d + timedelta(days=1) - timedelta(microseconds=1)
        return d

    normalized = s[:-1] + "+00:00" if s.endswith("Z") else s
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"Invalid ISO datetime {raw!r}.") from exc
    return _ensure_utc(dt)


def resolve_date_range(
    range_key: str = "30d",
    from_str: str | None = None,
    to_str: str | None = None,
    account_env: str = ACCOUNT_ENV_DEMO,
    now_utc: datetime | None = None,
) -> tuple[str, datetime, datetime, str]:
    """Validate and resolve preset/custom date range + account_env ('demo' | 'real')."""
    env = (account_env or ACCOUNT_ENV_DEMO).strip().lower()
    if env not in VALID_ACCOUNT_ENVS:
        raise ValueError(
            f"Invalid account_env={account_env!r}. Allowed: {sorted(VALID_ACCOUNT_ENVS)}."
        )

    rk = (range_key or "30d").strip().lower()
    now = _ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)

    if rk == "custom":
        if not from_str or not to_str:
            raise ValueError("Custom range requires both 'from' and 'to' query parameters.")
        start_dt = _parse_iso_bound(from_str, is_end=False)
        end_dt = _parse_iso_bound(to_str, is_end=True)
        if start_dt > end_dt:
            raise ValueError("Invalid date range: 'from' must be earlier than or equal to 'to'.")
        if (end_dt - start_dt) > timedelta(days=MAX_CUSTOM_RANGE_DAYS):
            raise ValueError(
                f"Custom date range exceeds maximum allowed span of {MAX_CUSTOM_RANGE_DAYS} days."
            )
        return rk, start_dt, end_dt, env

    if rk not in PRESET_RANGE_DAYS:
        allowed = sorted(PRESET_RANGE_DAYS.keys(), key=lambda k: PRESET_RANGE_DAYS[k]) + ["custom"]
        raise ValueError(f"Unsupported range={range_key!r}. Allowed: {allowed}.")

    end_dt = now
    start_dt = now - timedelta(days=PRESET_RANGE_DAYS[rk])
    return rk, start_dt, end_dt, env


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or val == "":
            return default
        f = float(val)
        return f if f == f else default
    except (TypeError, ValueError):
        return default


def _extract_baseline_return(baseline_json: dict[str, Any], key: str) -> float | None:
    sub = baseline_json.get(key)
    if isinstance(sub, dict):
        if "total_return_pct" in sub:
            return _safe_float(sub.get("total_return_pct"))
        if "net_return_pct" in sub:
            return _safe_float(sub.get("net_return_pct"))
    elif isinstance(sub, (int, float)):
        return float(sub)
    return None


def get_model_performance(
    session: Session,
    range_key: str = "30d",
    from_str: str | None = None,
    to_str: str | None = None,
    account_env: str = ACCOUNT_ENV_DEMO,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Compute AI Model Performance KPIs, OOS vs baseline comparisons, and promotion/rollback timeline."""
    rk, start_dt, end_dt, env = resolve_date_range(
        range_key=range_key,
        from_str=from_str,
        to_str=to_str,
        account_env=account_env,
        now_utc=now_utc,
    )

    # Strictly filter trades by account_env and date window
    all_env_trades = list(
        session.scalars(
            select(Trade)
            .where(
                Trade.account_env == env,
                Trade.opened_at >= start_dt,
                Trade.opened_at <= end_dt,
            )
            .order_by(Trade.opened_at.asc())
        ).all()
    )
    trades_by_model: dict[int, list[Trade]] = defaultdict(list)
    for t in all_env_trades:
        if t.model_version_id is not None:
            trades_by_model[t.model_version_id].append(t)

    # Models created or promoted inside [start_dt, end_dt], OR directly traded in this env/window
    all_models = list(
        session.scalars(select(ModelVersion).order_by(ModelVersion.created_at.desc())).all()
    )
    models_in_window: list[ModelVersion] = []
    for mv in all_models:
        c_at = _ensure_utc(mv.created_at) if mv.created_at else None
        p_at = _ensure_utc(mv.promoted_at) if mv.promoted_at else None
        in_time = (c_at is not None and start_dt <= c_at <= end_dt) or (
            p_at is not None and start_dt <= p_at <= end_dt
        )
        traded_in_env = mv.id in trades_by_model
        # In real account_env, ONLY include models actually traded in real OR approved active models in window
        if env == ACCOUNT_ENV_REAL:
            if traded_in_env:
                models_in_window.append(mv)
        elif in_time or traded_in_env:
            models_in_window.append(mv)

    # Rollback alerts in window (only relevant for demo unless real rollback exists)
    rollback_alerts = list(
        session.scalars(
            select(Alert)
            .where(
                Alert.category == "model_rollback",
                Alert.created_at >= start_dt,
                Alert.created_at <= end_dt,
            )
            .order_by(Alert.created_at.desc())
        ).all()
    )
    if env == ACCOUNT_ENV_REAL:
        rollback_alerts = [a for a in rollback_alerts if "real" in (a.message or "").lower()]

    if not models_in_window and not rollback_alerts:
        return {
            "account_env": env,
            "range": rk,
            "from_utc": start_dt.isoformat(),
            "to_utc": end_dt.isoformat(),
            "no_data": True,
            "summary": {
                "total_models": 0,
                "active_models": 0,
                "approved_models": 0,
                "promoted_count": 0,
                "rejected_count": 0,
                "rolled_back_count": 0,
                "avg_oos_return_pct": 0.0,
                "avg_oos_sharpe": 0.0,
                "best_model_tag": None,
                "best_oos_return_pct": 0.0,
                "live_trades_linked": 0,
                "live_net_pnl_usdt": 0.0,
                "live_win_rate": 0.0,
            },
            "models": [],
            "oos_vs_baseline": [],
            "timeline": [],
        }

    per_model_rows: list[dict[str, Any]] = []
    oos_vs_baseline: list[dict[str, Any]] = []
    timeline: list[dict[str, Any]] = []

    oos_returns: list[float] = []
    oos_sharpes: list[float] = []
    best_model_tag: str | None = None
    best_oos_return: float | None = None
    total_live_trades = 0
    total_live_wins = 0
    total_live_closed = 0
    total_live_pnl = 0.0

    effective_statuses: list[tuple[str, bool, bool]] = []
    for mv in models_in_window:
        metrics = mv.metrics_json or {}
        base = mv.baseline_comparison_json or {}

        expected_tf = (
            ALL_MARKET_AI_TIMEFRAME
            if (mv.symbol or "").upper().strip() == ALL_MARKET_AI_SYMBOL
            else None
        )
        m_valid, m_invalid_reasons = is_model_valid_for_active(
            metrics,
            val_start=mv.val_start,
            val_end=mv.val_end,
            expected_timeframe=expected_tf,
            model_timeframe=mv.timeframe,
        )
        eff_status = "invalid" if (mv.status == "active" and not m_valid) else mv.status
        eff_approved = bool(mv.approved_for_auto and m_valid)
        effective_statuses.append((eff_status, eff_approved, m_valid))

        oos_ret = _safe_float(
            metrics.get("total_return_pct", metrics.get("net_return_pct", 0.0))
        )
        oos_sharpe = _safe_float(
            metrics.get("sharpe", metrics.get("annualized_sharpe", 0.0))
        )
        oos_pf = _safe_float(metrics.get("profit_factor", 0.0))
        oos_dd = _safe_float(metrics.get("max_drawdown_pct", 0.0))
        oos_trades = int(
            _safe_float(
                metrics.get("oos_trades", metrics.get("total_trades", metrics.get("trades", 0)))
            )
        )

        bh_ret = _extract_baseline_return(base, "buy_and_hold")
        ma_ret = _extract_baseline_return(base, "ma_crossover")
        alpha_bh = (oos_ret - bh_ret) if bh_ret is not None else None
        alpha_ma = (oos_ret - ma_ret) if ma_ret is not None else None

        oos_returns.append(oos_ret)
        oos_sharpes.append(oos_sharpe)
        # Only valid (audit-clean, positive-OOS) models may claim "best_model_tag"!
        if m_valid and (best_oos_return is None or oos_ret > best_oos_return):
            best_oos_return = oos_ret
            best_model_tag = mv.version_tag

        linked = trades_by_model.get(mv.id, [])
        closed_linked = [t for t in linked if t.status == "closed"]
        wins_linked = sum(1 for t in closed_linked if (t.pnl or 0.0) > 0)
        pnl_linked = sum(float(t.pnl or 0.0) for t in closed_linked)
        win_rate_linked = (wins_linked / len(closed_linked)) if closed_linked else 0.0

        total_live_trades += len(linked)
        total_live_closed += len(closed_linked)
        total_live_wins += wins_linked
        total_live_pnl += pnl_linked

        per_model_rows.append(
            {
                "id": mv.id,
                "symbol": mv.symbol,
                "market_type": mv.market_type,
                "timeframe": mv.timeframe,
                "version_tag": mv.version_tag,
                "status": eff_status,
                "approved_for_auto": eff_approved,
                "valid_for_active": m_valid,
                "invalid_reasons": m_invalid_reasons,
                "decision_reason": mv.decision_reason,
                "created_at": _ensure_utc(mv.created_at).isoformat() if mv.created_at else None,
                "promoted_at": _ensure_utc(mv.promoted_at).isoformat() if mv.promoted_at else None,
                "oos_return_pct": round(oos_ret, 6),
                "oos_sharpe": round(oos_sharpe, 4),
                "oos_profit_factor": round(oos_pf, 4),
                "oos_max_drawdown_pct": round(oos_dd, 6),
                "oos_trades": oos_trades,
                "buy_and_hold_return_pct": round(bh_ret, 6) if bh_ret is not None else None,
                "ma_crossover_return_pct": round(ma_ret, 6) if ma_ret is not None else None,
                "alpha_vs_bh_pct": round(alpha_bh, 6) if alpha_bh is not None else None,
                "alpha_vs_ma_pct": round(alpha_ma, 6) if alpha_ma is not None else None,
                "live_trade_count": len(linked),
                "live_closed_count": len(closed_linked),
                "live_win_rate": round(win_rate_linked, 4),
                "live_net_pnl_usdt": round(pnl_linked, 4),
            }
        )

        oos_vs_baseline.append(
            {
                "version_tag": mv.version_tag,
                "symbol": mv.symbol,
                "status": eff_status,
                "approved_for_auto": eff_approved,
                "created_at": _ensure_utc(mv.created_at).isoformat() if mv.created_at else None,
                "model_return_pct": round(oos_ret, 6),
                "buy_and_hold_pct": round(bh_ret, 6) if bh_ret is not None else 0.0,
                "ma_crossover_pct": round(ma_ret, 6) if ma_ret is not None else 0.0,
                "sharpe": round(oos_sharpe, 4),
            }
        )

        c_at = _ensure_utc(mv.created_at) if mv.created_at else None
        p_at = _ensure_utc(mv.promoted_at) if mv.promoted_at else None
        if p_at is not None and start_dt <= p_at <= end_dt:
            timeline.append(
                {
                    "timestamp": p_at.isoformat(),
                    "event": "promoted",
                    "version_tag": mv.version_tag,
                    "symbol": mv.symbol,
                    "approved_for_auto": eff_approved,
                    "detail": mv.decision_reason or f"Promoted {mv.version_tag} ({eff_status})",
                }
            )
        elif c_at is not None and start_dt <= c_at <= end_dt:
            evt = (
                "rolled_back"
                if eff_status == "rolled_back"
                else ("rejected" if eff_status in ("rejected", "invalid") else "evaluated")
            )
            timeline.append(
                {
                    "timestamp": c_at.isoformat(),
                    "event": evt,
                    "version_tag": mv.version_tag,
                    "symbol": mv.symbol,
                    "approved_for_auto": eff_approved,
                    "detail": mv.decision_reason or f"Model {mv.version_tag} status={eff_status}",
                }
            )

    for a in rollback_alerts:
        timeline.append(
            {
                "timestamp": _ensure_utc(a.created_at).isoformat(),
                "event": "rollback",
                "version_tag": None,
                "symbol": None,
                "approved_for_auto": None,
                "detail": a.message,
            }
        )

    timeline.sort(key=lambda x: x["timestamp"], reverse=True)
    oos_vs_baseline.reverse()  # chronological order for charting

    active_count = sum(1 for st, _app, ok in effective_statuses if st == "active" and ok)
    approved_count = sum(1 for _st, app, ok in effective_statuses if app and ok)
    promoted_count = sum(
        1
        for m in models_in_window
        if m.promoted_at is not None and start_dt <= _ensure_utc(m.promoted_at) <= end_dt
    )
    rejected_count = sum(1 for st, _app, _ok in effective_statuses if st in ("rejected", "invalid"))
    rolled_back_count = max(
        sum(1 for m in models_in_window if m.status == "rolled_back"),
        len(rollback_alerts),
    )

    return {
        "account_env": env,
        "range": rk,
        "from_utc": start_dt.isoformat(),
        "to_utc": end_dt.isoformat(),
        "no_data": False,
        "summary": {
            "total_models": len(models_in_window),
            "active_models": active_count,
            "approved_models": approved_count,
            "promoted_count": promoted_count,
            "rejected_count": rejected_count,
            "rolled_back_count": rolled_back_count,
            "avg_oos_return_pct": round(sum(oos_returns) / len(oos_returns), 6) if oos_returns else 0.0,
            "avg_oos_sharpe": round(sum(oos_sharpes) / len(oos_sharpes), 4) if oos_sharpes else 0.0,
            "best_model_tag": best_model_tag,
            "best_oos_return_pct": round(best_oos_return or 0.0, 6),
            "live_trades_linked": total_live_trades,
            "live_net_pnl_usdt": round(total_live_pnl, 4),
            "live_win_rate": round(total_live_wins / total_live_closed, 4) if total_live_closed else 0.0,
        },
        "models": per_model_rows,
        "oos_vs_baseline": oos_vs_baseline,
        "timeline": timeline,
    }


def _classify_trade_mode(
    trade: Trade,
    approved_model_ids: set[int],
    bot_mode_by_key: dict[tuple[str, str], str],
) -> str:
    """Classify a trade as 'approved' or 'experimental'."""
    reason_low = (trade.reason or "").lower()
    if "experimental" in reason_low or "test_demo_trade" in reason_low:
        return "experimental"
    if trade.model_version_id is not None and trade.model_version_id in approved_model_ids:
        return "approved"
    b_mode = bot_mode_by_key.get((trade.symbol, trade.market_type))
    if b_mode == "experimental_demo_auto":
        return "experimental"
    if b_mode == "auto_demo" and trade.model_version_id in approved_model_ids:
        return "approved"
    return "experimental"


def _match_bot_id(symbol: str, market_type: str, bot_id: str | None) -> bool:
    if not bot_id or not bot_id.strip():
        return True
    target = bot_id.strip().upper()
    if target in ("ALL", "ALL_MARKET_AI"):
        return market_type == "usdtm_futures" if target == "ALL_MARKET_AI" else True
    if ":" in target:
        t_sym, t_mt = target.split(":", 1)
        return symbol.upper() == t_sym and market_type.upper() == t_mt
    return symbol.upper() == target


def get_bot_performance(
    session: Session,
    range_key: str = "30d",
    from_str: str | None = None,
    to_str: str | None = None,
    account_env: str = ACCOUNT_ENV_DEMO,
    bot_id: str | None = None,
    mode: str = "all",
    now_utc: datetime | None = None,
    mark_prices_override: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Compute AI Bot Performance: equity/drawdown curve, net PnL, win rate, leverage stats, per-bot breakdown."""
    rk, start_dt, end_dt, env = resolve_date_range(
        range_key=range_key,
        from_str=from_str,
        to_str=to_str,
        account_env=account_env,
        now_utc=now_utc,
    )
    mode_norm = (mode or "all").strip().lower()
    if mode_norm not in VALID_BOT_MODES:
        raise ValueError(f"Unsupported mode={mode!r}. Allowed: {sorted(VALID_BOT_MODES)}.")

    # Bots strictly scoped to account_env
    bots = list(
        session.scalars(
            select(BotState)
            .where(BotState.account_env == env)
            .order_by(BotState.symbol.asc(), BotState.market_type.asc())
        ).all()
    )
    bot_mode_by_key = {(b.symbol, b.market_type): b.execution_mode for b in bots}

    approved_model_ids = set(
        session.scalars(select(ModelVersion.id).where(ModelVersion.approved_for_auto.is_(True))).all()
    )

    # Trades strictly filtered by account_env & date window (opened_at or closed_at within [start_dt, end_dt])
    env_trades = list(
        session.scalars(
            select(Trade)
            .where(Trade.account_env == env)
            .order_by(Trade.opened_at.asc())
        ).all()
    )
    filtered_trades: list[Trade] = []
    for t in env_trades:
        o_at = _ensure_utc(t.opened_at) if t.opened_at else None
        c_at = _ensure_utc(t.closed_at) if t.closed_at else None
        in_win = (o_at is not None and start_dt <= o_at <= end_dt) or (
            c_at is not None and start_dt <= c_at <= end_dt
        )
        if not in_win:
            continue
        if not _match_bot_id(t.symbol, t.market_type, bot_id):
            continue
        t_mode = _classify_trade_mode(t, approved_model_ids, bot_mode_by_key)
        if mode_norm != "all" and t_mode != mode_norm:
            continue
        filtered_trades.append(t)

    # Equity snapshots strictly filtered by account_env & date window
    eq_rows = list(
        session.scalars(
            select(EquitySnapshot)
            .where(
                EquitySnapshot.account_env == env,
                EquitySnapshot.timestamp >= start_dt,
                EquitySnapshot.timestamp <= end_dt,
            )
            .order_by(EquitySnapshot.timestamp.asc())
        ).all()
    )
    if bot_id and bot_id.strip():
        eq_rows = [e for e in eq_rows if _match_bot_id(e.symbol, e.market_type, bot_id)]

    # Pause & Kill-switch markers inside [start_dt, end_dt]
    markers: list[dict[str, Any]] = []
    pause_rows = list(
        session.scalars(
            select(MarketSafetyDecision)
            .where(
                MarketSafetyDecision.decision == "PAUSE",
                MarketSafetyDecision.evaluated_at >= start_dt,
                MarketSafetyDecision.evaluated_at <= end_dt,
            )
            .order_by(MarketSafetyDecision.evaluated_at.desc())
            .limit(100)
        ).all()
    )
    for p in pause_rows:
        markers.append(
            {
                "timestamp": _ensure_utc(p.evaluated_at).isoformat(),
                "type": "PAUSE",
                "label": f"PAUSE ({p.symbol})",
                "detail": "; ".join(p.reasons_json or []) or "Market safety pause",
            }
        )
    ks_alerts = list(
        session.scalars(
            select(Alert)
            .where(
                Alert.category.in_(["kill_switch", "daily_loss_kill_switch", "real_kill_switch"]),
                Alert.created_at >= start_dt,
                Alert.created_at <= end_dt,
            )
            .order_by(Alert.created_at.desc())
            .limit(100)
        ).all()
    )
    for a in ks_alerts:
        is_real_alert = a.category == "real_kill_switch" or "real" in (a.message or "").lower()
        if (env == ACCOUNT_ENV_REAL and is_real_alert) or (env == ACCOUNT_ENV_DEMO and not is_real_alert):
            markers.append(
                {
                    "timestamp": _ensure_utc(a.created_at).isoformat(),
                    "type": "KILL_SWITCH",
                    "label": "KILL SWITCH",
                    "detail": a.message,
                }
            )
    markers.sort(key=lambda m: m["timestamp"], reverse=True)

    if not filtered_trades and not eq_rows:
        return {
            "account_env": env,
            "range": rk,
            "from_utc": start_dt.isoformat(),
            "to_utc": end_dt.isoformat(),
            "bot_id": bot_id or None,
            "mode": mode_norm,
            "no_data": True,
            "summary": {
                "realized_pnl_net_usdt": 0.0,
                "gross_pnl_usdt": 0.0,
                "unrealized_pnl_usdt": 0.0,
                "total_pnl_usdt": 0.0,
                "total_fees_usdt": 0.0,
                "total_slippage_usdt": 0.0,
                "total_funding_usdt": 0.0,
                "trade_count": 0,
                "closed_trade_count": 0,
                "open_trade_count": 0,
                "wins": 0,
                "losses": 0,
                "win_rate": 0.0,
                "profit_factor": 0.0,
                "avg_win_usdt": 0.0,
                "avg_loss_usdt": 0.0,
                "max_drawdown_pct": 0.0,
            },
            "leverage_stats": {
                "avg_leverage": 0.0,
                "min_leverage": 0,
                "max_leverage": 0,
                "distribution": {},
            },
            "equity_series": [],
            "per_bot": [],
            "markers": markers,
        }

    closed_trades = [t for t in filtered_trades if t.status == "closed"]
    open_trades = [t for t in filtered_trades if t.status == "open"]

    # Live mark prices for open trades unrealized PnL (demo-only fetch or override)
    mark_map: dict[str, float] = {}
    if open_trades:
        if mark_prices_override is not None:
            mark_map = dict(mark_prices_override)
        elif env == ACCOUNT_ENV_DEMO:
            fut_syms = sorted({t.symbol for t in open_trades if t.market_type == "usdtm_futures"})
            if fut_syms:
                try:
                    mark_map = fetch_demo_mark_prices(fut_syms)
                except Exception:
                    mark_map = {}

    def _trade_unrealized(t: Trade) -> float:
        mark = mark_map.get(t.symbol) or float(t.entry_price)
        qty = float(t.qty)
        entry = float(t.entry_price)
        raw = (mark - entry) * qty if t.side == "long" else (entry - mark) * qty
        return raw - float(t.fee or 0.0) - float(t.funding_paid or 0.0)

    total_fees = sum(float(t.fee or 0.0) for t in filtered_trades)
    total_slippage = sum(float(t.slippage or 0.0) for t in filtered_trades)
    total_funding = sum(float(t.funding_paid or 0.0) for t in filtered_trades)
    realized_net = sum(float(t.pnl or 0.0) for t in closed_trades)
    gross_pnl = realized_net + sum(
        float(t.fee or 0.0) + float(t.slippage or 0.0) + float(t.funding_paid or 0.0)
        for t in closed_trades
    )
    unrealized_pnl = sum(_trade_unrealized(t) for t in open_trades)

    wins_list = [float(t.pnl or 0.0) for t in closed_trades if (t.pnl or 0.0) > 0]
    losses_list = [float(t.pnl or 0.0) for t in closed_trades if (t.pnl or 0.0) < 0]
    wins = len(wins_list)
    losses = len(losses_list)
    win_rate = (wins / len(closed_trades)) if closed_trades else 0.0
    gross_wins = sum(wins_list)
    gross_losses = abs(sum(losses_list))
    profit_factor = (gross_wins / gross_losses) if gross_losses > 0 else (99.0 if gross_wins > 0 else 0.0)
    avg_win = (gross_wins / wins) if wins else 0.0
    avg_loss = (sum(losses_list) / losses) if losses else 0.0

    # Leverage stats across trades in window
    levs = [int(t.selected_leverage or t.leverage or 1) for t in filtered_trades]
    lev_dist: dict[str, int] = {}
    for lv in levs:
        k = f"{lv}x"
        lev_dist[k] = lev_dist.get(k, 0) + 1

    # Equity & Drawdown series
    equity_series: list[dict[str, Any]] = []
    max_dd = 0.0
    if eq_rows and mode_norm == "all":
        base_eq = float(eq_rows[0].equity)
        peak = base_eq
        for e in eq_rows:
            eq_val = float(e.equity)
            peak = max(peak, eq_val, float(e.peak_equity or eq_val))
            dd = max(float(e.drawdown_pct or 0.0), ((peak - eq_val) / peak) if peak > 0 else 0.0)
            max_dd = max(max_dd, dd)
            equity_series.append(
                {
                    "timestamp": _ensure_utc(e.timestamp).isoformat(),
                    "equity": round(eq_val, 4),
                    "drawdown_pct": round(dd, 6),
                    "cumulative_pnl_usdt": round(eq_val - base_eq, 4),
                }
            )
    else:
        # Build accurate cumulative equity curve from closed trades in window
        ts_row = session.get(TradingSettings, 1)
        start_cap = float(ts_row.simulated_capital_usdt) if ts_row else 100.0
        eq_val = start_cap
        peak = start_cap
        cum_pnl = 0.0
        ordered_closed = sorted(
            closed_trades,
            key=lambda t: _ensure_utc(t.closed_at or t.opened_at),
        )
        if ordered_closed:
            equity_series.append(
                {
                    "timestamp": start_dt.isoformat(),
                    "equity": round(start_cap, 4),
                    "drawdown_pct": 0.0,
                    "cumulative_pnl_usdt": 0.0,
                }
            )
        for t in ordered_closed:
            cum_pnl += float(t.pnl or 0.0)
            eq_val = start_cap + cum_pnl
            peak = max(peak, eq_val)
            dd = ((peak - eq_val) / peak) if peak > 0 else 0.0
            max_dd = max(max_dd, dd)
            ts = _ensure_utc(t.closed_at or t.opened_at)
            equity_series.append(
                {
                    "timestamp": ts.isoformat(),
                    "equity": round(eq_val, 4),
                    "drawdown_pct": round(dd, 6),
                    "cumulative_pnl_usdt": round(cum_pnl, 4),
                }
            )

    # Per-bot breakdown
    grouped: dict[tuple[str, str], list[Trade]] = defaultdict(list)
    for t in filtered_trades:
        grouped[(t.symbol, t.market_type)].append(t)

    bot_meta_map = {(b.symbol, b.market_type): b for b in bots}
    per_bot: list[dict[str, Any]] = []
    for (sym, mt), tlist in sorted(grouped.items()):
        c_list = [t for t in tlist if t.status == "closed"]
        o_list = [t for t in tlist if t.status == "open"]
        b_wins = sum(1 for t in c_list if (t.pnl or 0.0) > 0)
        b_realized = sum(float(t.pnl or 0.0) for t in c_list)
        b_unrealized = sum(_trade_unrealized(t) for t in o_list)
        b_fees = sum(float(t.fee or 0.0) for t in tlist)
        b_funding = sum(float(t.funding_paid or 0.0) for t in tlist)
        b_levs = [int(t.selected_leverage or t.leverage or 1) for t in tlist]

        # Per-bot drawdown from cumulative closed PnL
        b_eq = 100.0
        b_peak = 100.0
        b_dd = 0.0
        for t in sorted(c_list, key=lambda x: _ensure_utc(x.closed_at or x.opened_at)):
            b_eq += float(t.pnl or 0.0)
            b_peak = max(b_peak, b_eq)
            if b_peak > 0:
                b_dd = max(b_dd, (b_peak - b_eq) / b_peak)

        meta = bot_meta_map.get((sym, mt))
        per_bot.append(
            {
                "bot_id": f"{sym}:{mt}",
                "symbol": sym,
                "market_type": mt,
                "execution_mode": meta.execution_mode if meta else "signal_only",
                "running": bool(meta.running) if meta else False,
                "kill_switch_triggered": bool(meta.kill_switch_triggered) if meta else False,
                "trade_count": len(tlist),
                "closed_trades": len(c_list),
                "open_trades": len(o_list),
                "win_rate": round(b_wins / len(c_list), 4) if c_list else 0.0,
                "realized_pnl_net_usdt": round(b_realized, 4),
                "unrealized_pnl_usdt": round(b_unrealized, 4),
                "total_fees_usdt": round(b_fees, 4),
                "total_funding_usdt": round(b_funding, 4),
                "avg_leverage": round(sum(b_levs) / len(b_levs), 2) if b_levs else 0.0,
                "max_leverage": max(b_levs) if b_levs else 0,
                "max_drawdown_pct": round(b_dd, 6),
            }
        )

    return {
        "account_env": env,
        "range": rk,
        "from_utc": start_dt.isoformat(),
        "to_utc": end_dt.isoformat(),
        "bot_id": bot_id or None,
        "mode": mode_norm,
        "no_data": False,
        "summary": {
            "realized_pnl_net_usdt": round(realized_net, 4),
            "gross_pnl_usdt": round(gross_pnl, 4),
            "unrealized_pnl_usdt": round(unrealized_pnl, 4),
            "total_pnl_usdt": round(realized_net + unrealized_pnl, 4),
            "total_fees_usdt": round(total_fees, 4),
            "total_slippage_usdt": round(total_slippage, 4),
            "total_funding_usdt": round(total_funding, 4),
            "trade_count": len(filtered_trades),
            "closed_trade_count": len(closed_trades),
            "open_trade_count": len(open_trades),
            "wins": wins,
            "losses": losses,
            "win_rate": round(win_rate, 4),
            "profit_factor": round(profit_factor, 4),
            "avg_win_usdt": round(avg_win, 4),
            "avg_loss_usdt": round(avg_loss, 4),
            "max_drawdown_pct": round(max_dd, 6),
        },
        "leverage_stats": {
            "avg_leverage": round(sum(levs) / len(levs), 2) if levs else 0.0,
            "min_leverage": min(levs) if levs else 0,
            "max_leverage": max(levs) if levs else 0,
            "distribution": lev_dist,
        },
        "equity_series": equity_series,
        "per_bot": per_bot,
        "markers": markers,
    }
