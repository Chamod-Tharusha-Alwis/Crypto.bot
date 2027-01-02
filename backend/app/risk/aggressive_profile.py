"""Demo-only Aggressive Sizing Profile (OFF by default; Conservative stays default).

Rules:
- Margin per trade: 15% of wallet ($100 wallet = $15). Max 5 open positions.
- Leverage by coin tier:
    * BTC / ETH: 30x–75x
    * Large caps: 20x–50x
    * Established mid-caps & memes: 20x–30x
    * Small / new coins: up to 15x (1x–15x)
- NEVER exceeds the exchange's own leverage limit for that coin.
- Max loss at SL: 5% of wallet per trade (including estimated round-trip fees).
- Max daily loss: 15% of wallet.
- SAFETY INVARIANT: The 5% max loss at SL, 15% daily loss, exchange limit, and
  SL-well-before-liquidation limits ALWAYS beat the tier ranges — lowering leverage
  (even below the tier minimum!) or lowering margin as needed.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

from app.safety import (
    AGGRESSIVE_DEMO_MARGIN_PER_TRADE_PCT,
    AGGRESSIVE_DEMO_MAX_DAILY_LOSS_PCT,
    AGGRESSIVE_DEMO_MAX_LEVERAGE,
    AGGRESSIVE_DEMO_MAX_LOSS_PER_TRADE_PCT,
    AGGRESSIVE_DEMO_MAX_OPEN_TRADES,
    FUTURES_MIN_LEVERAGE,
    SafetyViolationError,
    assert_stop_before_liquidation,
    estimate_isolated_liquidation_price,
)

BTC_ETH_SYMBOLS: frozenset[str] = frozenset({"BTCUSDT", "ETHUSDT"})

LARGE_CAP_SYMBOLS: frozenset[str] = frozenset(
    {
        "SOLUSDT",
        "BNBUSDT",
        "XRPUSDT",
        "ADAUSDT",
        "AVAXUSDT",
        "LINKUSDT",
        "DOTUSDT",
        "LTCUSDT",
        "TONUSDT",
        "SUIUSDT",
        "TRXUSDT",
        "NEARUSDT",
        "BCHUSDT",
        "ATOMUSDT",
        "UNIUSDT",
        "XLMUSDT",
        "HBARUSDT",
    }
)

ESTABLISHED_MID_CAP_AND_MEME_SYMBOLS: frozenset[str] = frozenset(
    {
        "DOGEUSDT",
        "1000PEPEUSDT",
        "PEPEUSDT",
        "1000SHIBUSDT",
        "SHIBUSDT",
        "WIFUSDT",
        "1000BONKUSDT",
        "BONKUSDT",
        "1000FLOKIUSDT",
        "FLOKIUSDT",
        "ARBUSDT",
        "OPUSDT",
        "APTUSDT",
        "INJUSDT",
        "AAVEUSDT",
        "FILUSDT",
        "ICPUSDT",
        "ETCUSDT",
        "FETUSDT",
        "RENDERUSDT",
        "TIAUSDT",
        "SEIUSDT",
        "JUPUSDT",
        "ORDIUSDT",
        "STXUSDT",
        "RUNEUSDT",
        "IMXUSDT",
        "MKRUSDT",
        "GRTUSDT",
        "LDOUSDT",
        "PENDLEUSDT",
        "ENAUSDT",
        "WLDUSDT",
        "ONDOUSDT",
        "GALAUSDT",
        "SANDUSDT",
        "MANAUSDT",
        "ENJUSDT",
        "TURBOUSDT",
        "POPCATUSDT",
        "PENGUUSDT",
        "PNUTUSDT",
        "NEIROUSDT",
        "TRUMPUSDT",
        "FARTCOINUSDT",
        "CRVUSDT",
        "ENSUSDT",
        "SNXUSDT",
        "COMPUSDT",
    }
)

COIN_TIER_RANGES: dict[str, tuple[int, int, str]] = {
    "btc_eth": (2, 5, "BTC/ETH (2x–5x)"),
    "large_cap": (2, 5, "Large Cap (2x–5x)"),
    "mid_cap_meme": (1, 4, "Established Mid-Cap / Meme (1x–4x)"),
    "small_new": (1, 3, "Small / New Coin (1x–3x)"),
}

ESTIMATED_TAKER_ROUNDTRIP_FEE_PCT: float = 0.0008  # 0.04% entry + 0.04% exit


@dataclass(frozen=True)
class AggressiveSizingResult:
    symbol: str
    tier: str
    tier_label: str
    tier_min_leverage: int
    tier_max_leverage: int
    coin_exchange_max_leverage: int
    selected_leverage: int
    leverage_lowered_below_tier_min: bool
    margin_lowered_below_target: bool
    target_margin_usdt: float
    actual_margin_usdt: float
    notional_usdt: float
    qty: float
    max_loss_cap_usdt: float
    estimated_loss_at_sl_usdt: float
    estimated_loss_at_sl_pct_wallet: float
    liquidation_price: float
    sl_to_liq_buffer_pct: float
    sl_ceiling_leverage: int
    loss_ceiling_leverage: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "tier": self.tier,
            "tier_label": self.tier_label,
            "tier_min_leverage": self.tier_min_leverage,
            "tier_max_leverage": self.tier_max_leverage,
            "coin_exchange_max_leverage": self.coin_exchange_max_leverage,
            "selected_leverage": self.selected_leverage,
            "leverage_lowered_below_tier_min": self.leverage_lowered_below_tier_min,
            "margin_lowered_below_target": self.margin_lowered_below_target,
            "target_margin_usdt": round(self.target_margin_usdt, 4),
            "actual_margin_usdt": round(self.actual_margin_usdt, 4),
            "notional_usdt": round(self.notional_usdt, 4),
            "qty": round(self.qty, 6),
            "max_loss_cap_usdt": round(self.max_loss_cap_usdt, 4),
            "estimated_loss_at_sl_usdt": round(self.estimated_loss_at_sl_usdt, 4),
            "estimated_loss_at_sl_pct_wallet": round(self.estimated_loss_at_sl_pct_wallet, 6),
            "liquidation_price": round(self.liquidation_price, 6),
            "sl_to_liq_buffer_pct": round(self.sl_to_liq_buffer_pct, 6),
            "sl_ceiling_leverage": self.sl_ceiling_leverage,
            "loss_ceiling_leverage": self.loss_ceiling_leverage,
            "reason": self.reason,
        }


def classify_coin_leverage_tier(
    symbol: str,
    quote_volume_24h: float | None = None,
    listing_age_days: float | None = None,
) -> tuple[str, int, int, str]:
    """Return (tier_key, tier_min_lev, tier_max_lev, label) for a USDT-M perpetual."""
    sym = symbol.upper().strip()
    if sym in BTC_ETH_SYMBOLS:
        lo, hi, lbl = COIN_TIER_RANGES["btc_eth"]
        return "btc_eth", lo, hi, lbl
    if sym in LARGE_CAP_SYMBOLS:
        lo, hi, lbl = COIN_TIER_RANGES["large_cap"]
        return "large_cap", lo, hi, lbl
    if sym in ESTABLISHED_MID_CAP_AND_MEME_SYMBOLS:
        lo, hi, lbl = COIN_TIER_RANGES["mid_cap_meme"]
        return "mid_cap_meme", lo, hi, lbl
    # Heuristic fallback: established coins with >= 180d history and >= $100M 24h volume
    if (
        listing_age_days is not None
        and listing_age_days >= 180
        and quote_volume_24h is not None
        and quote_volume_24h >= 100_000_000.0
    ):
        lo, hi, lbl = COIN_TIER_RANGES["mid_cap_meme"]
        return "mid_cap_meme", lo, hi, lbl
    lo, hi, lbl = COIN_TIER_RANGES["small_new"]
    return "small_new", lo, hi, lbl


def compute_aggressive_worst_case_summary(wallet_usdt: float) -> dict[str, Any]:
    """Compute transparent worst-case loss numbers required before confirming Aggressive Demo profile."""
    w = max(10.0, float(wallet_usdt))
    margin_per_trade = w * AGGRESSIVE_DEMO_MARGIN_PER_TRADE_PCT
    max_open = AGGRESSIVE_DEMO_MAX_OPEN_TRADES
    loss_per_trade = w * AGGRESSIVE_DEMO_MAX_LOSS_PER_TRADE_PCT
    daily_loss = w * AGGRESSIVE_DEMO_MAX_DAILY_LOSS_PCT
    all_5_sl = loss_per_trade * max_open
    return {
        "wallet_usdt": round(w, 2),
        "margin_per_trade_pct": AGGRESSIVE_DEMO_MARGIN_PER_TRADE_PCT,
        "margin_per_trade_usdt": round(margin_per_trade, 2),
        "max_open_trades": max_open,
        "max_total_margin_usdt": round(margin_per_trade * max_open, 2),
        "max_loss_per_trade_pct": AGGRESSIVE_DEMO_MAX_LOSS_PER_TRADE_PCT,
        "worst_case_loss_per_trade_usdt": round(loss_per_trade, 2),
        "max_daily_loss_pct": AGGRESSIVE_DEMO_MAX_DAILY_LOSS_PCT,
        "worst_case_daily_loss_usdt": round(daily_loss, 2),
        "worst_case_all_5_sl_hit_usdt": round(all_5_sl, 2),
        "worst_case_all_5_sl_hit_pct": round(all_5_sl / w, 4),
        "tiers": {
            k: {"min": lo, "max": hi, "label": lbl}
            for k, (lo, hi, lbl) in COIN_TIER_RANGES.items()
        },
        "warning_text": (
            f"DEMO ONLY — Aggressive Profile on ${w:,.2f} wallet: up to ${margin_per_trade:,.2f} (15%) margin/trade, "
            f"max {max_open} open trades (${margin_per_trade * max_open:,.2f} max margin). "
            f"Worst-case loss at SL: ${loss_per_trade:,.2f} (5%) per trade; daily Kill Switch at ${daily_loss:,.2f} (15%); "
            f"simultaneous 5x SL gap risk up to ${all_5_sl:,.2f} (25%). Limits always override tier leverage ranges."
        ),
    }


def compute_aggressive_demo_sizing(
    symbol: str,
    side: str,
    entry_price: float,
    stop_loss: float,
    wallet_usdt: float,
    coin_exchange_max_leverage: int = 20,
    mmr: float = 0.004,
    fee_roundtrip_pct: float = ESTIMATED_TAKER_ROUNDTRIP_FEE_PCT,
    safety_filter_decision: str = "TRADE",
    quote_volume_24h: float | None = None,
    listing_age_days: float | None = None,
    user_max_leverage: int = AGGRESSIVE_DEMO_MAX_LEVERAGE,
) -> AggressiveSizingResult:
    """Compute Aggressive Demo position sizing & leverage (hard-capped at 5x max).

    Hard invariants:
    1. Leverage <= min(coin_exchange_max_leverage, tier_max, user_max_leverage, 5x).
    2. SL triggers WELL BEFORE isolated liquidation (<= 45% of distance to liquidation).
    3. Loss at SL (after round-trip fees) <= 5% of wallet (or 2.5% under REDUCE).
    4. Limits ALWAYS beat the tier range: leverage drops below tier_min (down to 1x)
       and margin drops below 15% whenever required to satisfy invariants 1-3!
    """
    if entry_price <= 0 or stop_loss <= 0 or wallet_usdt <= 0:
        raise SafetyViolationError("entry_price, stop_loss, and wallet_usdt must be positive.")

    norm_side = side.lower().strip()
    if norm_side not in ("long", "short"):
        raise SafetyViolationError(f"Invalid side={side!r}.")
    if norm_side == "long" and stop_loss >= entry_price:
        raise SafetyViolationError("Long stop_loss must be below entry_price.")
    if norm_side == "short" and stop_loss <= entry_price:
        raise SafetyViolationError("Short stop_loss must be above entry_price.")

    tier, tier_min, tier_max, tier_label = classify_coin_leverage_tier(
        symbol, quote_volume_24h=quote_volume_24h, listing_age_days=listing_age_days
    )
    exch_max = max(1, int(coin_exchange_max_leverage))
    safe_mmr = max(0.0, min(float(mmr), 0.25))
    fee_rt = max(0.0, float(fee_roundtrip_pct))
    sl_dist_pct = abs(entry_price - stop_loss) / entry_price

    safety_upper = (safety_filter_decision or "TRADE").upper()
    if safety_upper == "PAUSE":
        raise SafetyViolationError("Market Safety Filter is PAUSE — no new entries allowed.")

    reduce_mult = 0.5 if safety_upper == "REDUCE" else 1.0
    target_margin = wallet_usdt * AGGRESSIVE_DEMO_MARGIN_PER_TRADE_PCT * reduce_mult
    max_loss_cap = wallet_usdt * AGGRESSIVE_DEMO_MAX_LOSS_PER_TRADE_PCT * reduce_mult

    # 1. Pre-liquidation ceiling: ensures SL <= 45% of distance to isolated liquidation!
    #    For long: (1 - liq/entry) = (1/L - mmr). Require sl_dist_pct <= 0.45 * (1/L - mmr)
    #    => 1/L >= sl_dist_pct / 0.45 + mmr => L <= floor(1 / (sl_dist_pct / 0.45 + mmr))
    denom_liq = (sl_dist_pct / 0.45) + safe_mmr
    sl_ceiling_lev = max(1, int(math.floor(1.0 / max(denom_liq, 1e-6))))

    # 2. 5% max-loss-at-SL leverage ceiling at full 15% target margin:
    #    target_margin * L * (sl_dist_pct + fee_rt) <= max_loss_cap
    loss_per_dollar_notional = sl_dist_pct + fee_rt
    loss_ceiling_lev = max(
        1,
        int(math.floor(max_loss_cap / max(target_margin * loss_per_dollar_notional, 1e-12))),
    )

    # 3. Pick highest leverage within tier that NEVER breaks exchange max, user max, hard 5x cap, pre-liq, or 5% loss limit.
    #    Limits ALWAYS beat the tier range — allowed to drop below tier_min down to 1x!
    eff_user_cap = max(FUTURES_MIN_LEVERAGE, min(int(user_max_leverage), AGGRESSIVE_DEMO_MAX_LEVERAGE))
    selected_lev = min(
        tier_max,
        exch_max,
        sl_ceiling_lev,
        loss_ceiling_lev,
        eff_user_cap,
        AGGRESSIVE_DEMO_MAX_LEVERAGE,
    )
    if safety_upper == "REDUCE":
        selected_lev = min(selected_lev, 1)
    selected_lev = max(FUTURES_MIN_LEVERAGE, int(selected_lev))

    # Double-check liquidation distance (for extreme wide SL, drop leverage down until SL passes check).
    while selected_lev > 1:
        try:
            assert_stop_before_liquidation(
                norm_side,
                entry_price,
                stop_loss,
                selected_lev,
                maintenance_margin_rate=safe_mmr,
                max_liq_distance_fraction=0.5,
                max_leverage_limit=AGGRESSIVE_DEMO_MAX_LEVERAGE,
            )
            break
        except SafetyViolationError:
            selected_lev -= 1

    # 4. Size notional: start from target_margin * selected_lev, then cap strictly by max_loss_cap!
    #    If even at 1x the 15% margin would lose > 5% of wallet at SL, margin is automatically reduced!
    max_notional_by_loss = max_loss_cap / max(loss_per_dollar_notional, 1e-9)
    raw_notional = target_margin * selected_lev
    notional_usdt = min(raw_notional, max_notional_by_loss)
    actual_margin = notional_usdt / selected_lev
    qty = notional_usdt / entry_price

    est_loss_usdt = notional_usdt * loss_per_dollar_notional
    est_loss_pct = est_loss_usdt / wallet_usdt

    liq_price = estimate_isolated_liquidation_price(
        norm_side,
        entry_price,
        selected_lev,
        maintenance_margin_rate=safe_mmr,
        max_leverage_limit=AGGRESSIVE_DEMO_MAX_LEVERAGE,
    )
    sl_to_liq_buf = abs(stop_loss - liq_price) / entry_price

    lowered_lev = selected_lev < tier_min
    lowered_margin = actual_margin < (target_margin - 1e-4)

    notes: list[str] = [
        f"Aggressive Demo {tier_label}: selected {selected_lev}x (exch max {exch_max}x, "
        f"SL-liq cap {sl_ceiling_lev}x, 5%-loss cap {loss_ceiling_lev}x)"
    ]
    if lowered_lev:
        notes.append(f"lowered below tier min {tier_min}x by safety/loss limits")
    if lowered_margin:
        notes.append(f"margin lowered ${actual_margin:.2f} < ${target_margin:.2f} to cap SL loss <= 5%")

    return AggressiveSizingResult(
        symbol=symbol.upper().strip(),
        tier=tier,
        tier_label=tier_label,
        tier_min_leverage=tier_min,
        tier_max_leverage=tier_max,
        coin_exchange_max_leverage=exch_max,
        selected_leverage=selected_lev,
        leverage_lowered_below_tier_min=lowered_lev,
        margin_lowered_below_target=lowered_margin,
        target_margin_usdt=target_margin,
        actual_margin_usdt=actual_margin,
        notional_usdt=notional_usdt,
        qty=qty,
        max_loss_cap_usdt=max_loss_cap,
        estimated_loss_at_sl_usdt=est_loss_usdt,
        estimated_loss_at_sl_pct_wallet=est_loss_pct,
        liquidation_price=liq_price,
        sl_to_liq_buffer_pct=sl_to_liq_buf,
        sl_ceiling_leverage=sl_ceiling_lev,
        loss_ceiling_leverage=loss_ceiling_lev,
        reason="; ".join(notes),
    )
