"""Trading Settings service: presets (Conservative default, Balanced, Aggressive),
strict backend validation mirroring PostgreSQL CHECK constraints, live safety preview,
and immutable settings change history audit log (DEMO ONLY; applies to NEW trades only)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import TradingSettings, TradingSettingsHistory
from app.observability.logging import record_system_log
from app.risk.aggressive_profile import (
    compute_aggressive_demo_sizing,
    compute_aggressive_worst_case_summary,
)
from app.risk.dynamic_leverage import get_leverage_bracket_cache, select_dynamic_leverage
from app.safety import (
    ALLOWED_SETTINGS_PRESETS,
    ALLOWED_SIZING_PROFILES,
    ALLOWED_TRADE_DIRECTIONS,
    FUTURES_MAX_LEVERAGE,
    FUTURES_MIN_LEVERAGE,
    MAX_DAILY_LOSS_PCT,
    MAX_OPEN_TRADES,
    MAX_RISK_PER_TRADE_PCT,
    MAX_TOTAL_OPEN_RISK_PCT,
    SafetyViolationError,
    assert_paper_demo_mode,
    estimate_isolated_liquidation_price,
)

TRADING_PRESETS: dict[str, dict[str, Any]] = {
    "conservative": {
        "preset_name": "conservative",
        "label": "Conservative (Default)",
        "description": "Tight 1x–3x leverage, 0.5% risk/trade, 2% daily & open risk (shared across up to 10 trades), high confidence bar.",
        "simulated_capital_usdt": 100.0,
        "min_leverage": 1,
        "max_leverage": 3,
        "risk_per_trade_pct": 0.005,
        "daily_loss_limit_pct": 0.02,
        "max_total_open_risk_pct": 0.02,
        "max_open_trades": 10,
        "allowed_direction": "both",
        "coin_whitelist": [],
        "coin_blacklist": [],
        "min_ai_confidence": 0.60,
        "min_expected_net_return_pct": 0.003,
        "sl_atr_multiplier": 2.0,
        "tp_rr_ratio": 2.0,
        "max_hold_bars": 24,
    },
    "balanced": {
        "preset_name": "balanced",
        "label": "Balanced",
        "description": "Moderate 1x–5x leverage, 0.75% risk/trade, 2.5% daily & open risk (shared across up to 10 trades).",
        "simulated_capital_usdt": 100.0,
        "min_leverage": 1,
        "max_leverage": 5,
        "risk_per_trade_pct": 0.0075,
        "daily_loss_limit_pct": 0.025,
        "max_total_open_risk_pct": 0.025,
        "max_open_trades": 10,
        "allowed_direction": "both",
        "coin_whitelist": [],
        "coin_blacklist": [],
        "min_ai_confidence": 0.56,
        "min_expected_net_return_pct": 0.002,
        "sl_atr_multiplier": 2.0,
        "tp_rr_ratio": 2.0,
        "max_hold_bars": 18,
    },
    "aggressive": {
        "preset_name": "aggressive",
        "label": "Aggressive",
        "description": "Dynamic 1x–5x range (hard 5x cap), full 1% risk/trade, 3% daily/open caps across up to 10 trades.",
        "simulated_capital_usdt": 100.0,
        "min_leverage": 1,
        "max_leverage": 5,
        "risk_per_trade_pct": 0.01,
        "daily_loss_limit_pct": 0.03,
        "max_total_open_risk_pct": 0.03,
        "max_open_trades": 10,
        "allowed_direction": "both",
        "coin_whitelist": [],
        "coin_blacklist": [],
        "min_ai_confidence": 0.54,
        "min_expected_net_return_pct": 0.0015,
        "sl_atr_multiplier": 1.5,
        "tp_rr_ratio": 2.2,
        "max_hold_bars": 12,
    },
}

HARD_SAFETY_LIMITS: dict[str, Any] = {
    "min_leverage": FUTURES_MIN_LEVERAGE,
    "max_leverage": FUTURES_MAX_LEVERAGE,
    "max_risk_per_trade_pct": MAX_RISK_PER_TRADE_PCT,
    "max_daily_loss_limit_pct": MAX_DAILY_LOSS_PCT,
    "max_total_open_risk_pct": MAX_TOTAL_OPEN_RISK_PCT,
    "max_open_trades": MAX_OPEN_TRADES,
    "min_ai_confidence_range": [0.50, 0.95],
    "min_expected_net_return_range": [0.0, 0.10],
    "sl_atr_multiplier_range": [0.5, 5.0],
    "tp_rr_ratio_range": [1.0, 6.0],
    "max_hold_bars_range": [1, 168],
}


def _normalize_coin_list(raw: list[str] | None) -> list[str]:
    if not raw:
        return []
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in raw:
        sym = str(item).upper().strip()
        if not sym:
            continue
        if not sym.isalnum() or len(sym) < 3 or len(sym) > 20:
            raise SafetyViolationError(f"Invalid coin symbol in list: {item!r}.")
        if sym not in seen:
            seen.add(sym)
            cleaned.append(sym)
    return cleaned


def validate_trading_settings_dict(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate every field strictly against hardcoded safety limits (mirrors PostgreSQL CHECKs)."""
    assert_paper_demo_mode(get_settings().trading_mode)

    preset = str(raw.get("preset_name") or "custom").lower().strip()
    if preset not in ALLOWED_SETTINGS_PRESETS:
        raise SafetyViolationError(
            f"Invalid preset_name={preset!r}. Allowed: {sorted(ALLOWED_SETTINGS_PRESETS)}"
        )

    min_lev = int(raw["min_leverage"])
    max_lev = int(raw["max_leverage"])
    if min_lev < FUTURES_MIN_LEVERAGE or min_lev > FUTURES_MAX_LEVERAGE:
        raise SafetyViolationError(
            f"min_leverage ({min_lev}x) outside hard bounds [1x, {FUTURES_MAX_LEVERAGE}x]."
        )
    if max_lev < FUTURES_MIN_LEVERAGE or max_lev > FUTURES_MAX_LEVERAGE:
        raise SafetyViolationError(
            f"max_leverage ({max_lev}x) outside hard bounds [1x, {FUTURES_MAX_LEVERAGE}x]."
        )
    if min_lev > max_lev:
        raise SafetyViolationError(
            f"min_leverage ({min_lev}x) cannot exceed max_leverage ({max_lev}x)."
        )

    risk_pct = float(raw["risk_per_trade_pct"])
    if not (0.0 < risk_pct <= MAX_RISK_PER_TRADE_PCT + 1e-12):
        raise SafetyViolationError(
            f"risk_per_trade_pct ({risk_pct:.4%}) exceeds hard ceiling {MAX_RISK_PER_TRADE_PCT:.2%}."
        )

    daily_pct = float(raw["daily_loss_limit_pct"])
    if not (0.0 < daily_pct <= MAX_DAILY_LOSS_PCT + 1e-12):
        raise SafetyViolationError(
            f"daily_loss_limit_pct ({daily_pct:.4%}) exceeds hard ceiling {MAX_DAILY_LOSS_PCT:.2%}."
        )

    open_risk_pct = float(raw["max_total_open_risk_pct"])
    if not (0.0 < open_risk_pct <= MAX_TOTAL_OPEN_RISK_PCT + 1e-12):
        raise SafetyViolationError(
            f"max_total_open_risk_pct ({open_risk_pct:.4%}) exceeds hard ceiling {MAX_TOTAL_OPEN_RISK_PCT:.2%}."
        )

    max_trades = int(raw["max_open_trades"])
    if not (1 <= max_trades <= MAX_OPEN_TRADES):
        raise SafetyViolationError(
            f"max_open_trades ({max_trades}) must be between 1 and {MAX_OPEN_TRADES}."
        )

    direction = str(raw["allowed_direction"]).lower().strip()
    if direction not in ALLOWED_TRADE_DIRECTIONS:
        raise SafetyViolationError(
            f"Invalid allowed_direction={direction!r}. Allowed: {sorted(ALLOWED_TRADE_DIRECTIONS)}"
        )

    wl = _normalize_coin_list(raw.get("coin_whitelist"))
    bl = _normalize_coin_list(raw.get("coin_blacklist"))
    overlap = sorted(set(wl) & set(bl))
    if overlap:
        raise SafetyViolationError(
            f"Coins cannot appear in both whitelist and blacklist: {', '.join(overlap)}."
        )

    min_conf = float(raw["min_ai_confidence"])
    if not (0.50 <= min_conf <= 0.95):
        raise SafetyViolationError(
            f"min_ai_confidence ({min_conf}) must be between 0.50 and 0.95."
        )

    min_ret = float(raw["min_expected_net_return_pct"])
    if not (0.0 <= min_ret <= 0.10):
        raise SafetyViolationError(
            f"min_expected_net_return_pct ({min_ret}) must be between 0.0 and 0.10."
        )

    sl_mult = float(raw["sl_atr_multiplier"])
    if not (0.5 <= sl_mult <= 5.0):
        raise SafetyViolationError(f"sl_atr_multiplier ({sl_mult}) must be between 0.5 and 5.0.")

    tp_rr = float(raw["tp_rr_ratio"])
    if not (1.0 <= tp_rr <= 6.0):
        raise SafetyViolationError(f"tp_rr_ratio ({tp_rr}) must be between 1.0 and 6.0.")

    hold_bars = int(raw["max_hold_bars"])
    if not (1 <= hold_bars <= 168):
        raise SafetyViolationError(f"max_hold_bars ({hold_bars}) must be between 1 and 168.")

    sim_cap = float(raw.get("simulated_capital_usdt", 100.0))
    if not (10.0 <= sim_cap <= 1_000_000.0):
        raise SafetyViolationError(
            f"simulated_capital_usdt ({sim_cap}) must be between $10 and $1,000,000."
        )

    sizing_profile = str(raw.get("sizing_profile") or "standard").strip().lower()
    if sizing_profile not in ALLOWED_SIZING_PROFILES:
        raise SafetyViolationError(
            f"Invalid sizing_profile={sizing_profile!r}. Allowed: {sorted(ALLOWED_SIZING_PROFILES)}"
        )

    return {
        "preset_name": preset,
        "sizing_profile": sizing_profile,
        "simulated_capital_usdt": round(sim_cap, 2),
        "min_leverage": min_lev,
        "max_leverage": max_lev,
        "risk_per_trade_pct": round(risk_pct, 6),
        "daily_loss_limit_pct": round(daily_pct, 6),
        "max_total_open_risk_pct": round(open_risk_pct, 6),
        "max_open_trades": max_trades,
        "allowed_direction": direction,
        "coin_whitelist": wl,
        "coin_blacklist": bl,
        "min_ai_confidence": round(min_conf, 4),
        "min_expected_net_return_pct": round(min_ret, 6),
        "sl_atr_multiplier": round(sl_mult, 3),
        "tp_rr_ratio": round(tp_rr, 3),
        "max_hold_bars": hold_bars,
        "early_exit_mode": (
            str(raw.get("early_exit_mode") or "alert_only").strip().lower()
            if str(raw.get("early_exit_mode") or "alert_only").strip().lower() in ("off", "alert_only", "auto")
            else "alert_only"
        ),
    }


def compute_min_leverage_warnings(
    settings_dict: dict[str, Any],
    preview_safe_leverage: int | None = None,
    safety_filter_decision: str = "TRADE",
) -> list[str]:
    """Warn whenever user's min_leverage is above dynamic safety caps (trades will be SKIPPED)."""
    min_lev = int(settings_dict.get("min_leverage", 1))
    warnings: list[str] = []
    if safety_filter_decision.upper() == "PAUSE":
        warnings.append(
            "Market Safety Filter is PAUSE (0x cap): all new entries are blocked regardless of leverage settings."
        )
    if preview_safe_leverage is not None and preview_safe_leverage > 0 and min_lev > preview_safe_leverage:
        warnings.append(
            f"Min leverage ({min_lev}x) is above the current safe leverage cap ({preview_safe_leverage}x) "
            "— matching trades will be SKIPPED because safety limits always win."
        )
    if min_lev > 1:
        warnings.append(
            f"Min leverage ({min_lev}x) exceeds REDUCE safety cap (1x): all new trades are skipped during REDUCE."
        )
    if min_lev > 2:
        warnings.append(
            f"Min leverage ({min_lev}x) exceeds high-volatility cap (2x at ATR > 4%): volatile coins will be skipped."
        )
    if min_lev > 5:
        warnings.append(
            f"Min leverage ({min_lev}x) exceeds standard volatility cap (5x at ATR > 1.5%): most coins will be skipped."
        )
    return warnings


def serialize_trading_settings(row: TradingSettings) -> dict[str, Any]:
    sim_cap = float(getattr(row, "simulated_capital_usdt", 100.0) or 100.0)
    sizing_profile = getattr(row, "sizing_profile", "standard") or "standard"
    agg_confirmed_at = getattr(row, "aggressive_confirmed_at", None)
    out = {
        "preset_name": row.preset_name,
        "sizing_profile": sizing_profile,
        "aggressive_demo_enabled": bool(sizing_profile == "aggressive_demo" and agg_confirmed_at is not None),
        "aggressive_confirmed_at": agg_confirmed_at.isoformat() if agg_confirmed_at else None,
        "aggressive_worst_case": compute_aggressive_worst_case_summary(sim_cap),
        "simulated_capital_usdt": sim_cap,
        "min_leverage": row.min_leverage,
        "max_leverage": row.max_leverage,
        "risk_per_trade_pct": row.risk_per_trade_pct,
        "daily_loss_limit_pct": row.daily_loss_limit_pct,
        "max_total_open_risk_pct": row.max_total_open_risk_pct,
        "max_open_trades": row.max_open_trades,
        "allowed_direction": row.allowed_direction,
        "coin_whitelist": list(row.coin_whitelist_json or []),
        "coin_blacklist": list(row.coin_blacklist_json or []),
        "min_ai_confidence": row.min_ai_confidence,
        "min_expected_net_return_pct": row.min_expected_net_return_pct,
        "sl_atr_multiplier": row.sl_atr_multiplier,
        "tp_rr_ratio": row.tp_rr_ratio,
        "max_hold_bars": row.max_hold_bars,
        "early_exit_mode": getattr(row, "early_exit_mode", "alert_only") or "alert_only",
        "updated_by": row.updated_by,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "applies_to_new_trades_only": True,
    }
    out["warnings"] = compute_min_leverage_warnings(out)
    return out


def get_or_create_trading_settings(session: Session) -> TradingSettings:
    """Return singleton TradingSettings row, seeding the Conservative preset by default."""
    row = session.get(TradingSettings, 1)
    if row is not None:
        return row

    default = TRADING_PRESETS["conservative"]
    now = datetime.now(timezone.utc)
    row = TradingSettings(
        id=1,
        preset_name="conservative",
        simulated_capital_usdt=default["simulated_capital_usdt"],
        min_leverage=default["min_leverage"],
        max_leverage=default["max_leverage"],
        risk_per_trade_pct=default["risk_per_trade_pct"],
        daily_loss_limit_pct=default["daily_loss_limit_pct"],
        max_total_open_risk_pct=default["max_total_open_risk_pct"],
        max_open_trades=default["max_open_trades"],
        allowed_direction=default["allowed_direction"],
        coin_whitelist_json=[],
        coin_blacklist_json=[],
        min_ai_confidence=default["min_ai_confidence"],
        min_expected_net_return_pct=default["min_expected_net_return_pct"],
        sl_atr_multiplier=default["sl_atr_multiplier"],
        tp_rr_ratio=default["tp_rr_ratio"],
        max_hold_bars=default["max_hold_bars"],
        updated_by="system",
        updated_at=now,
    )
    session.add(row)
    session.flush()
    session.add(
        TradingSettingsHistory(
            changed_by="system",
            preset_name="conservative",
            previous_settings_json=None,
            new_settings_json=serialize_trading_settings(row),
            diff_summary="Initialized default Conservative trading settings (applies to new trades only).",
            note="Initial system default",
            changed_at=now,
        )
    )
    session.commit()
    session.refresh(row)
    return row


def _build_diff_summary(prev: dict[str, Any], nxt: dict[str, Any]) -> str:
    tracked = (
        "preset_name",
        "min_leverage",
        "max_leverage",
        "risk_per_trade_pct",
        "daily_loss_limit_pct",
        "max_total_open_risk_pct",
        "max_open_trades",
        "allowed_direction",
        "coin_whitelist",
        "coin_blacklist",
        "min_ai_confidence",
        "min_expected_net_return_pct",
        "sl_atr_multiplier",
        "tp_rr_ratio",
        "max_hold_bars",
    )
    diffs: list[str] = []
    for k in tracked:
        if prev.get(k) != nxt.get(k):
            diffs.append(f"{k}: {prev.get(k)} -> {nxt.get(k)}")
    return "; ".join(diffs) if diffs else "No parameter values changed."


def update_trading_settings(
    session: Session,
    payload: dict[str, Any],
    changed_by: str = "admin",
    note: str | None = None,
    confirm_aggressive: bool = False,
) -> tuple[TradingSettings, TradingSettingsHistory]:
    """Validate, persist, and audit Trading Settings changes (applies to NEW trades only).

    Switching sizing_profile to 'aggressive_demo' STRICTLY requires confirm_aggressive=True.
    """
    clean = validate_trading_settings_dict(payload)
    row = get_or_create_trading_settings(session)
    prev_snapshot = serialize_trading_settings(row)
    now = datetime.now(timezone.utc)

    was_aggressive = (getattr(row, "sizing_profile", "standard") == "aggressive_demo")
    wants_aggressive = (clean["sizing_profile"] == "aggressive_demo")
    if wants_aggressive and not was_aggressive and not confirm_aggressive:
        raise SafetyViolationError(
            "Switching to the Demo Aggressive sizing profile (15% margin/trade, up to 75x BTC/ETH, "
            "5% max SL loss, 15% daily loss) requires explicit confirmation (confirm_aggressive=true)."
        )

    row.preset_name = clean["preset_name"]
    row.sizing_profile = clean["sizing_profile"]
    if wants_aggressive:
        if not was_aggressive or row.aggressive_confirmed_at is None:
            row.aggressive_confirmed_at = now
    else:
        row.aggressive_confirmed_at = None
    row.simulated_capital_usdt = clean["simulated_capital_usdt"]
    row.min_leverage = clean["min_leverage"]
    row.max_leverage = clean["max_leverage"]
    row.risk_per_trade_pct = clean["risk_per_trade_pct"]
    row.daily_loss_limit_pct = clean["daily_loss_limit_pct"]
    row.max_total_open_risk_pct = clean["max_total_open_risk_pct"]
    row.max_open_trades = clean["max_open_trades"]
    row.allowed_direction = clean["allowed_direction"]
    row.coin_whitelist_json = clean["coin_whitelist"]
    row.coin_blacklist_json = clean["coin_blacklist"]
    row.min_ai_confidence = clean["min_ai_confidence"]
    row.min_expected_net_return_pct = clean["min_expected_net_return_pct"]
    row.sl_atr_multiplier = clean["sl_atr_multiplier"]
    row.tp_rr_ratio = clean["tp_rr_ratio"]
    row.max_hold_bars = clean["max_hold_bars"]
    row.updated_by = changed_by
    row.updated_at = now

    new_snapshot = serialize_trading_settings(row)
    diff = _build_diff_summary(prev_snapshot, new_snapshot)

    hist = TradingSettingsHistory(
        changed_by=changed_by,
        preset_name=clean["preset_name"],
        previous_settings_json=prev_snapshot,
        new_settings_json=new_snapshot,
        diff_summary=diff,
        note=note.strip() if note else None,
        changed_at=now,
    )
    session.add(hist)
    session.commit()
    session.refresh(row)
    session.refresh(hist)

    record_system_log(
        session,
        "INFO",
        "trading_settings",
        f"Trading settings updated by {changed_by} (new trades only): {diff}",
    )
    return row, hist


def list_trading_settings_history(session: Session, limit: int = 50) -> list[dict[str, Any]]:
    rows = list(
        session.scalars(
            select(TradingSettingsHistory)
            .order_by(TradingSettingsHistory.changed_at.desc(), TradingSettingsHistory.id.desc())
            .limit(limit)
        ).all()
    )
    return [
        {
            "id": h.id,
            "changed_by": h.changed_by,
            "preset_name": h.preset_name,
            "diff_summary": h.diff_summary,
            "note": h.note,
            "previous_settings": h.previous_settings_json,
            "new_settings": h.new_settings_json,
            "changed_at": h.changed_at.isoformat() if h.changed_at else None,
        }
        for h in rows
    ]


def check_symbol_and_direction_allowed(
    settings_dict: dict[str, Any],
    symbol: str,
    side: str,
) -> tuple[bool, str | None]:
    """Enforce coin whitelist, coin blacklist, and allowed_direction for NEW trades."""
    sym = symbol.upper().strip()
    norm_side = side.lower().strip()

    bl = [s.upper() for s in (settings_dict.get("coin_blacklist") or [])]
    if sym in bl:
        return False, f"Coin {sym} is in user coin blacklist."

    wl = [s.upper() for s in (settings_dict.get("coin_whitelist") or [])]
    if wl and sym not in wl:
        return False, f"Coin {sym} is not in user coin whitelist ({', '.join(wl[:8])})."

    allowed_dir = str(settings_dict.get("allowed_direction") or "both").lower()
    if allowed_dir == "long_only" and norm_side != "long":
        return False, f"Direction '{norm_side}' blocked by user setting allowed_direction='long_only'."
    if allowed_dir == "short_only" and norm_side != "short":
        return False, f"Direction '{norm_side}' blocked by user setting allowed_direction='short_only'."
    return True, None


def preview_trade_with_settings(
    settings_payload: dict[str, Any],
    symbol: str = "BTCUSDT",
    side: str = "long",
    entry_price: float = 65_000.0,
    atr_pct: float = 0.012,
    account_equity: float = 10_000.0,
    safety_filter_decision: str = "TRADE",
    coin_exchange_max_leverage: int | None = None,
    mmr: float | None = None,
) -> dict[str, Any]:
    """Dry-run preview showing dynamic leverage, margin, max loss ($/%), SL/TP, and liquidation price."""
    clean = validate_trading_settings_dict(settings_payload)
    sym = symbol.upper().strip()
    norm_side = side.lower().strip()
    if norm_side not in ("long", "short"):
        raise SafetyViolationError("Preview side must be 'long' or 'short'.")
    if entry_price <= 0 or account_equity <= 0 or atr_pct <= 0:
        raise SafetyViolationError("entry_price, account_equity, and atr_pct must be positive.")

    sl_dist_pct = max(atr_pct * clean["sl_atr_multiplier"], 0.005)
    sl_dist = entry_price * sl_dist_pct
    stop_loss = (entry_price - sl_dist) if norm_side == "long" else (entry_price + sl_dist)
    tp_dist = sl_dist * clean["tp_rr_ratio"]
    take_profit = (entry_price + tp_dist) if norm_side == "long" else (entry_price - tp_dist)

    # STRICT 1% (or lower user risk_per_trade_pct) dollar risk sizing FIRST — leverage NEVER increases dollar risk!
    eff_equity = account_equity * (0.5 if safety_filter_decision.upper() == "REDUCE" else 1.0)
    max_loss_usdt = eff_equity * clean["risk_per_trade_pct"]
    qty = max_loss_usdt / max(sl_dist, 1e-9)
    notional_usdt = qty * entry_price

    bracket = get_leverage_bracket_cache().get_bracket(sym, notional_usdt=notional_usdt)
    eff_exch_max = coin_exchange_max_leverage if coin_exchange_max_leverage is not None else bracket.max_leverage
    eff_mmr = mmr if mmr is not None else bracket.mmr

    if clean.get("sizing_profile") == "aggressive_demo":
        wc = compute_aggressive_worst_case_summary(account_equity)
        allowed_ok, filter_reason = check_symbol_and_direction_allowed(clean, sym, norm_side)
        if safety_filter_decision.upper() == "PAUSE":
            return {
                "symbol": sym,
                "side": norm_side,
                "sizing_profile": "aggressive_demo",
                "entry_price": round(entry_price, 6),
                "atr_pct": round(atr_pct, 6),
                "account_equity": round(account_equity, 2),
                "safety_filter_decision": "PAUSE",
                "would_skip": True,
                "skip_reason": "Market Safety Filter is PAUSE — 0x leverage, new entries blocked.",
                "min_leverage_exceeds_safety_cap": False,
                "warnings": [wc["warning_text"]],
                "selected_leverage": 0,
                "safe_leverage": 0,
                "min_leverage": 1,
                "max_leverage": FUTURES_MAX_LEVERAGE,
                "coin_exchange_max_leverage": eff_exch_max,
                "leverage_reason": "PAUSED 0x",
                "position_qty": 0.0,
                "notional_usdt": 0.0,
                "isolated_margin_required_usdt": 0.0,
                "max_loss_usdt": 0.0,
                "max_loss_pct": 0.0,
                "stop_loss_price": round(stop_loss, 6),
                "take_profit_price": round(take_profit, 6),
                "liquidation_price": 0.0,
                "sl_to_liq_buffer_pct": 0.0,
                "max_hold_bars": clean["max_hold_bars"],
                "aggressive_worst_case": wc,
            }
        agg = compute_aggressive_demo_sizing(
            symbol=sym,
            side=norm_side,
            entry_price=entry_price,
            stop_loss=stop_loss,
            wallet_usdt=account_equity,
            coin_exchange_max_leverage=eff_exch_max,
            mmr=eff_mmr,
            safety_filter_decision=safety_filter_decision,
            user_max_leverage=clean["max_leverage"],
        )
        return {
            "symbol": sym,
            "side": norm_side,
            "sizing_profile": "aggressive_demo",
            "coin_tier": agg.tier_label,
            "entry_price": round(entry_price, 6),
            "atr_pct": round(atr_pct, 6),
            "account_equity": round(account_equity, 2),
            "safety_filter_decision": safety_filter_decision.upper(),
            "would_skip": not allowed_ok,
            "skip_reason": None if allowed_ok else filter_reason,
            "min_leverage_exceeds_safety_cap": False,
            "warnings": [wc["warning_text"]],
            "selected_leverage": agg.selected_leverage,
            "safe_leverage": agg.selected_leverage,
            "min_leverage": agg.tier_min_leverage,
            "max_leverage": agg.tier_max_leverage,
            "coin_exchange_max_leverage": agg.coin_exchange_max_leverage,
            "leverage_reason": agg.reason,
            "position_qty": round(agg.qty, 6),
            "notional_usdt": round(agg.notional_usdt, 2),
            "isolated_margin_required_usdt": round(agg.actual_margin_usdt, 2),
            "max_loss_usdt": round(agg.estimated_loss_at_sl_usdt, 2),
            "max_loss_pct": round(agg.estimated_loss_at_sl_pct_wallet, 6),
            "stop_loss_price": round(stop_loss, 6),
            "take_profit_price": round(take_profit, 6),
            "liquidation_price": round(agg.liquidation_price, 6),
            "sl_to_liq_buffer_pct": round(agg.sl_to_liq_buffer_pct, 6),
            "max_hold_bars": clean["max_hold_bars"],
            "aggressive_worst_case": wc,
        }

    lev_res = select_dynamic_leverage(
        symbol=sym,
        stop_loss_distance_pct=sl_dist_pct,
        atr_pct=atr_pct,
        safety_filter_decision=safety_filter_decision,
        coin_exchange_max_leverage=eff_exch_max,
        mmr=eff_mmr,
        notional_usdt=notional_usdt,
        min_leverage=clean["min_leverage"],
        max_leverage=clean["max_leverage"],
    )

    # Under PAUSE, leverage is strictly 0x and NO position/margin is allowed!
    if safety_filter_decision.upper() == "PAUSE" or lev_res.safe_leverage <= 0:
        qty = 0.0
        notional_usdt = 0.0
        max_loss_usdt = 0.0
        margin_required = 0.0
        liq_price = 0.0
        sl_to_liq_pct = 0.0
    else:
        # Buying-power cap at safe_leverage (never exceeds equity * safe_lev * 0.98)
        max_notional_at_lev = eff_equity * lev_res.safe_leverage * 0.98
        if notional_usdt > max_notional_at_lev:
            notional_usdt = max_notional_at_lev
            qty = notional_usdt / entry_price
            max_loss_usdt = qty * sl_dist

        margin_required = notional_usdt / lev_res.safe_leverage
        liq_price = estimate_isolated_liquidation_price(
            side=norm_side,
            entry_price=entry_price,
            leverage=lev_res.safe_leverage,
            maintenance_margin_rate=eff_mmr,
        )
        sl_to_liq_pct = abs(stop_loss - liq_price) / entry_price

    allowed_ok, filter_reason = check_symbol_and_direction_allowed(clean, sym, norm_side)
    would_skip = False
    skip_reason: str | None = None
    if safety_filter_decision.upper() == "PAUSE":
        would_skip = True
        skip_reason = "Market Safety Filter is PAUSE — 0x leverage, new entries blocked (active stops kept)."
    elif not allowed_ok:
        would_skip = True
        skip_reason = filter_reason
    elif lev_res.skipped_below_min_leverage:
        would_skip = True
        skip_reason = lev_res.skip_reason

    warnings = compute_min_leverage_warnings(
        clean,
        preview_safe_leverage=lev_res.safe_leverage,
        safety_filter_decision=safety_filter_decision,
    )

    return {
        "symbol": sym,
        "side": norm_side,
        "entry_price": round(entry_price, 6),
        "atr_pct": round(atr_pct, 6),
        "account_equity": round(account_equity, 2),
        "safety_filter_decision": safety_filter_decision.upper(),
        "would_skip": would_skip,
        "skip_reason": skip_reason,
        "min_leverage_exceeds_safety_cap": bool(
            clean["min_leverage"] > lev_res.safe_leverage
        ),
        "warnings": warnings,
        "selected_leverage": lev_res.selected_leverage,
        "safe_leverage": lev_res.safe_leverage,
        "min_leverage": clean["min_leverage"],
        "max_leverage": clean["max_leverage"],
        "coin_exchange_max_leverage": lev_res.coin_exchange_max_leverage,
        "leverage_reason": lev_res.leverage_reason,
        "position_qty": round(qty, 6),
        "notional_usdt": round(notional_usdt, 2),
        "isolated_margin_required_usdt": round(margin_required, 2),
        "max_loss_usdt": round(max_loss_usdt, 2),
        "max_loss_pct": round(max_loss_usdt / account_equity, 6),
        "stop_loss_price": round(stop_loss, 6),
        "take_profit_price": round(take_profit, 6),
        "liquidation_price": round(liq_price, 6),
        "sl_to_liq_buffer_pct": round(sl_to_liq_pct, 6),
        "max_hold_bars": clean["max_hold_bars"],
    }
