"""Dynamic Per-Coin Auto-Leverage Engine for USDT-M Futures (DEMO ONLY).

Selects safe integer leverage within user's [min_leverage, max_leverage] range (hard max 20x) using:
1. Live Binance Demo leverage brackets (max_leverage & maintenance_margin_rate for notional)
2. Pre-liquidation ceiling: floor(0.45 / (stop_loss_distance_pct + mmr))
3. Volatility tier cap based on hourly ATR%
4. Market Safety Filter cap (1x when REDUCE; user max_leverage otherwise)

SAFETY LIMITS ALWAYS WIN:
- If `safe_leverage < user_min_leverage`, the trade is SKIPPED (`skipped_below_min_leverage=True`).
  Safe leverage is NEVER raised to meet the user's minimum!
- Position sizing is ALWAYS computed strictly from risk_per_trade_pct (<= 1%) and stop-loss
  distance FIRST; leverage only determines isolated margin required and NEVER increases dollar risk.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import time
from typing import Any

from app.config import get_settings
from app.safety import (
    FUTURES_MAX_LEVERAGE,
    FUTURES_MIN_LEVERAGE,
    MARKET_TYPE_FUTURES,
    SafetyViolationError,
    assert_paper_demo_mode,
)

DEFAULT_FALLBACK_MAX_LEVERAGE = 20
DEFAULT_FALLBACK_MMR = 0.004
BRACKET_CACHE_TTL_SECONDS = 1800.0


@dataclass(frozen=True)
class LeverageBracket:
    symbol: str
    max_leverage: int
    mmr: float
    notional_cap: float = 50_000.0
    source: str = "fallback_default"


@dataclass(frozen=True)
class DynamicLeverageResult:
    symbol: str
    selected_leverage: int
    safe_leverage: int
    min_leverage_requested: int
    max_leverage_requested: int
    coin_exchange_max_leverage: int
    mmr: float
    sl_ceiling_leverage: int
    volatility_tier_cap: int
    safety_cap: int
    isolated_margin_required: float
    leverage_reason: str
    skipped_below_min_leverage: bool = False
    skip_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "selected_leverage": self.selected_leverage,
            "safe_leverage": self.safe_leverage,
            "min_leverage_requested": self.min_leverage_requested,
            "max_leverage_requested": self.max_leverage_requested,
            "coin_exchange_max_leverage": self.coin_exchange_max_leverage,
            "mmr": self.mmr,
            "sl_ceiling_leverage": self.sl_ceiling_leverage,
            "volatility_tier_cap": self.volatility_tier_cap,
            "safety_cap": self.safety_cap,
            "isolated_margin_required": round(self.isolated_margin_required, 4),
            "leverage_reason": self.leverage_reason,
            "skipped_below_min_leverage": self.skipped_below_min_leverage,
            "skip_reason": self.skip_reason,
        }


class LeverageBracketCache:
    """In-memory TTL cache for Binance Demo USDT-M leverage tiers (demo-fapi.binance.com)."""

    def __init__(self, ttl_seconds: float = BRACKET_CACHE_TTL_SECONDS) -> None:
        self.ttl_seconds = ttl_seconds
        self._tiers_by_symbol: dict[str, list[dict[str, Any]]] = {}
        self._fetched_at: float = 0.0

    def clear(self) -> None:
        self._tiers_by_symbol.clear()
        self._fetched_at = 0.0

    def _refresh_if_needed(self, exchange: Any | None = None) -> None:
        now = time.monotonic()
        if self._tiers_by_symbol and (now - self._fetched_at) < self.ttl_seconds:
            return
        settings = get_settings()
        if exchange is None and (
            not settings.binance_demo_api_key or not settings.binance_demo_api_secret
        ):
            return
        try:
            from app.execution.binance_demo import build_binance_demo_client

            client = exchange or build_binance_demo_client(MARKET_TYPE_FUTURES)
            raw = client.fetch_leverage_tiers()
            parsed: dict[str, list[dict[str, Any]]] = {}
            if isinstance(raw, dict):
                for ccxt_sym, tiers in raw.items():
                    norm = str(ccxt_sym).split(":")[0].replace("/", "").upper()
                    if isinstance(tiers, list) and tiers:
                        parsed[norm] = tiers
            if parsed:
                self._tiers_by_symbol = parsed
                self._fetched_at = now
        except Exception:
            pass

    def get_bracket(
        self,
        symbol: str,
        notional_usdt: float = 1_000.0,
        exchange: Any | None = None,
    ) -> LeverageBracket:
        sym = symbol.upper().strip()
        self._refresh_if_needed(exchange=exchange)
        tiers = self._tiers_by_symbol.get(sym)
        if not tiers:
            return LeverageBracket(
                symbol=sym,
                max_leverage=DEFAULT_FALLBACK_MAX_LEVERAGE,
                mmr=DEFAULT_FALLBACK_MMR,
                source="fallback_default",
            )

        sorted_tiers = sorted(
            tiers,
            key=lambda t: float(t.get("minNotional") or t.get("floor") or 0.0),
        )
        chosen = sorted_tiers[0]
        for t in sorted_tiers:
            lo = float(t.get("minNotional") or t.get("floor") or 0.0)
            hi = float(t.get("maxNotional") or t.get("cap") or float("inf"))
            if lo <= notional_usdt <= hi:
                chosen = t
                break
            if notional_usdt > hi:
                chosen = t

        max_lev = max(1, int(float(chosen.get("maxLeverage") or DEFAULT_FALLBACK_MAX_LEVERAGE)))
        mmr = float(chosen.get("maintenanceMarginRate") or DEFAULT_FALLBACK_MMR)
        if not (0.0 <= mmr < 0.5):
            mmr = DEFAULT_FALLBACK_MMR
        cap = float(chosen.get("maxNotional") or chosen.get("cap") or 50_000.0)
        return LeverageBracket(
            symbol=sym,
            max_leverage=max_lev,
            mmr=mmr,
            notional_cap=cap,
            source="binance_demo_live",
        )


_GLOBAL_BRACKET_CACHE = LeverageBracketCache()


def get_leverage_bracket_cache() -> LeverageBracketCache:
    return _GLOBAL_BRACKET_CACHE


def volatility_tier_cap_from_atr(atr_pct: float | None) -> int:
    """Map hourly ATR% to conservative integer leverage cap (up to FUTURES_MAX_LEVERAGE=20)."""
    if atr_pct is None or not math.isfinite(atr_pct) or atr_pct <= 0:
        return 2
    if atr_pct > 0.06:
        return 1
    if atr_pct > 0.04:
        return 2
    if atr_pct > 0.025:
        return 3
    if atr_pct > 0.015:
        return 5
    if atr_pct > 0.010:
        return 10
    if atr_pct > 0.006:
        return 15
    return FUTURES_MAX_LEVERAGE


def select_dynamic_leverage(
    symbol: str,
    stop_loss_distance_pct: float,
    atr_pct: float | None,
    safety_filter_decision: str = "TRADE",
    coin_exchange_max_leverage: int = DEFAULT_FALLBACK_MAX_LEVERAGE,
    mmr: float = DEFAULT_FALLBACK_MMR,
    notional_usdt: float = 0.0,
    manual_cap: int | None = None,
    leverage_mode: str = "auto",
    min_leverage: int = 1,
    max_leverage: int | None = None,
) -> DynamicLeverageResult:
    """Compute safe integer leverage within [min_leverage, max_leverage] (capped at 20x).

    SAFETY LIMITS ALWAYS WIN: if `safe_leverage < min_leverage`, returns
    `skipped_below_min_leverage=True` and NEVER raises `safe_leverage` up to `min_leverage`.
    """
    assert_paper_demo_mode(get_settings().trading_mode)
    sym = symbol.upper().strip()

    req_min = int(min_leverage)
    req_max = int(max_leverage) if max_leverage is not None else FUTURES_MAX_LEVERAGE
    if req_min < FUTURES_MIN_LEVERAGE or req_max > FUTURES_MAX_LEVERAGE or req_min > req_max:
        raise SafetyViolationError(
            f"Invalid leverage range [{req_min}x, {req_max}x]; must satisfy "
            f"1 <= min_leverage <= max_leverage <= {FUTURES_MAX_LEVERAGE}."
        )

    exch_max = max(1, int(coin_exchange_max_leverage))
    safe_mmr = max(0.0, min(float(mmr), 0.25))
    sl_dist = max(float(stop_loss_distance_pct), 1e-4)

    # 1. Pre-liquidation ceiling: guarantees SL triggers well before isolated liquidation.
    sl_ceiling = max(1, int(math.floor(0.45 / (sl_dist + safe_mmr))))

    # 2. Volatility tier cap from hourly ATR%.
    vol_cap = volatility_tier_cap_from_atr(atr_pct)

    # 3. Safety filter & user/bot cap.
    effective_cap = req_max
    if manual_cap is not None:
        effective_cap = min(
            effective_cap, max(FUTURES_MIN_LEVERAGE, min(int(manual_cap), FUTURES_MAX_LEVERAGE))
        )
    safety_upper = (safety_filter_decision or "TRADE").upper()

    # Hard PAUSE lock: PAUSE NEVER allows leverage or new entries (strictly 0x)!
    if safety_upper == "PAUSE":
        atr_str = f"{atr_pct:.2%}" if (atr_pct is not None and math.isfinite(atr_pct)) else "n/a"
        pause_msg = "Market Safety Filter is PAUSE — 0x leverage, new entries blocked."
        return DynamicLeverageResult(
            symbol=sym,
            selected_leverage=0,
            safe_leverage=0,
            min_leverage_requested=req_min,
            max_leverage_requested=req_max,
            coin_exchange_max_leverage=exch_max,
            mmr=safe_mmr,
            sl_ceiling_leverage=sl_ceiling,
            volatility_tier_cap=vol_cap,
            safety_cap=0,
            isolated_margin_required=0.0,
            leverage_reason=(
                f"PAUSED 0x [range {req_min}x–{req_max}x] "
                f"(safety PAUSE -> 0x; new entries blocked; ATR {atr_str})"
            ),
            skipped_below_min_leverage=True,
            skip_reason=pause_msg,
        )

    safety_cap = 1 if safety_upper == "REDUCE" else effective_cap

    if leverage_mode == "manual" and manual_cap is not None:
        safe_lev = min(exch_max, sl_ceiling, safety_cap, FUTURES_MAX_LEVERAGE)
        mode_tag = f"Manual cap {effective_cap}x"
    else:
        safe_lev = min(exch_max, sl_ceiling, vol_cap, safety_cap, FUTURES_MAX_LEVERAGE)
        mode_tag = f"Auto {safe_lev}x"

    safe_lev = max(FUTURES_MIN_LEVERAGE, min(int(safe_lev), FUTURES_MAX_LEVERAGE))

    # 4. SAFETY LIMITS ALWAYS WIN: if safe_lev < user min_leverage -> SKIP, never raise!
    skipped = safe_lev < req_min
    skip_reason: str | None = None
    if skipped:
        skip_reason = (
            f"Safe leverage ({safe_lev}x) is below user minimum ({req_min}x); "
            f"skipping trade — safety limits always win (never raised)."
        )

    margin_req = (float(notional_usdt) / safe_lev) if notional_usdt > 0 else 0.0
    atr_str = f"{atr_pct:.2%}" if (atr_pct is not None and math.isfinite(atr_pct)) else "n/a"
    reason = (
        f"{mode_tag} [range {req_min}x–{req_max}x] "
        f"(exch {exch_max}x, SL {sl_dist:.2%}+MMR {safe_mmr:.2%} -> {sl_ceiling}x, "
        f"ATR {atr_str} -> {vol_cap}x, safety {safety_upper} -> {safety_cap}x)"
    )
    if skipped and skip_reason:
        reason = f"SKIPPED: {skip_reason} | {reason}"

    return DynamicLeverageResult(
        symbol=sym,
        selected_leverage=safe_lev,
        safe_leverage=safe_lev,
        min_leverage_requested=req_min,
        max_leverage_requested=req_max,
        coin_exchange_max_leverage=exch_max,
        mmr=safe_mmr,
        sl_ceiling_leverage=sl_ceiling,
        volatility_tier_cap=vol_cap,
        safety_cap=safety_cap,
        isolated_margin_required=margin_req,
        leverage_reason=reason,
        skipped_below_min_leverage=skipped,
        skip_reason=skip_reason,
    )
