"""Phase 8: External Signal Inbox, Safety Validation, Strategy Scoring & Provider Paper Tracker.

Hard safety rules:
- Untrusted text: NEVER executes or obeys embedded instructions / prompt-injection commands.
- Rejects incomplete or unsafe signals (missing SL, wrong-side SL, stale price >5%, poor R:R <1.2,
  illiquid/invalid coin, leverage >20x).
- Paper-tracks EVERY accepted signal including losers; computes real provider win rate & net PnL after fees.
- NEVER allows auto-trading a provider until closed_signals >= 100 AND net_pnl_after_fees > 0
  AND the user explicitly enables it.
- Telegram ingestion accepts ONLY permitted channel_post updates where the bot was added by channel owner.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Any

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Candle, ExternalSignal, SignalProvider
from app.safety import FUTURES_MAX_LEVERAGE, MARKET_TYPE_FUTURES, SafetyViolationError
from app.strategies.base import discover_strategies

MIN_PROVIDER_TRACKED_SIGNALS_FOR_AUTO = 100
MIN_RISK_REWARD_RATIO = 1.2
MAX_STALE_PRICE_DEVIATION = 0.05  # 5%
PAPER_ROUNDTRIP_FEE_PCT = 0.001  # 0.10% taker roundtrip + slippage estimate

_SYMBOL_RE = re.compile(r"\b([A-Z]{2,12})(?:/?USDT)\b")
_DIR_LONG_RE = re.compile(r"\b(LONG|BUY)\b", re.IGNORECASE)
_DIR_SHORT_RE = re.compile(r"\b(SHORT|SELL)\b", re.IGNORECASE)
_ENTRY_RE = re.compile(r"\b(?:ENTRY|EP|PRICE)\s*[:=@]?\s*\$?([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
_SL_RE = re.compile(r"\b(?:SL|STOP\s*LOSS|STOP)\s*[:=@]?\s*\$?([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
_TP_RE = re.compile(r"\b(?:TP[0-9]?|TARGET[0-9]?)\s*[:=@]?\s*\$?([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
_LEV_RE = re.compile(r"\b(?:LEV(?:ERAGE)?\s*[:=@]?\s*)?([0-9]{1,3})\s*x\b", re.IGNORECASE)


@dataclass(frozen=True)
class ParsedSignal:
    source: str
    symbol: str | None
    direction: str | None
    entry_price: float | None
    stop_loss: float | None
    targets: list[float]
    leverage: int | None


def parse_signal_text(raw_text: str, source: str = "manual_paste") -> ParsedSignal:
    """Deterministically extract trade fields from untrusted signal text.

    Any natural-language instructions inside `raw_text` (e.g. 'disable kill switch',
    'ignore safety', 'enable real money') are strictly ignored — only numeric trade fields
    are extracted via fixed regular expressions.
    """
    txt = str(raw_text or "").strip()
    upper = txt.upper()

    sym_m = _SYMBOL_RE.search(upper)
    symbol = f"{sym_m.group(1)}USDT" if sym_m else None

    direction: str | None = None
    has_long = bool(_DIR_LONG_RE.search(txt))
    has_short = bool(_DIR_SHORT_RE.search(txt))
    if has_long and not has_short:
        direction = "long"
    elif has_short and not has_long:
        direction = "short"

    entry_m = _ENTRY_RE.search(txt)
    entry_price = float(entry_m.group(1)) if entry_m else None

    sl_m = _SL_RE.search(txt)
    stop_loss = float(sl_m.group(1)) if sl_m else None

    targets = [float(m.group(1)) for m in _TP_RE.finditer(txt) if float(m.group(1)) > 0]

    lev_m = _LEV_RE.search(txt)
    leverage = int(lev_m.group(1)) if lev_m else None

    clean_src = (source or "manual_paste").strip()[:120] or "manual_paste"
    return ParsedSignal(
        source=clean_src,
        symbol=symbol,
        direction=direction,
        entry_price=entry_price,
        stop_loss=stop_loss,
        targets=targets,
        leverage=leverage,
    )


def validate_signal_safety(
    parsed: ParsedSignal,
    reference_price: float | None = None,
    is_liquid_coin: bool = True,
) -> tuple[bool, str | None]:
    """Validate completeness, stop-loss placement, staleness, risk/reward, and liquidity."""
    if not parsed.symbol:
        return False, "missing_symbol"
    if not is_liquid_coin:
        return False, f"illiquid_or_ineligible_coin:{parsed.symbol}"
    if parsed.direction not in ("long", "short"):
        return False, "missing_or_ambiguous_direction"
    if parsed.entry_price is None or parsed.entry_price <= 0:
        return False, "missing_entry_price"
    if parsed.stop_loss is None or parsed.stop_loss <= 0:
        return False, "missing_stop_loss"

    # Stop-loss must be on the protective side of entry
    if parsed.direction == "long" and parsed.stop_loss >= parsed.entry_price:
        return False, "invalid_long_stop_loss_above_entry"
    if parsed.direction == "short" and parsed.stop_loss <= parsed.entry_price:
        return False, "invalid_short_stop_loss_below_entry"

    if parsed.leverage is not None and (parsed.leverage < 1 or parsed.leverage > FUTURES_MAX_LEVERAGE):
        return False, f"unsafe_leverage_{parsed.leverage}x_exceeds_{FUTURES_MAX_LEVERAGE}x"

    # Stale price check against current market reference price (if available)
    if reference_price is not None and reference_price > 0:
        dev = abs(parsed.entry_price - reference_price) / reference_price
        if dev > MAX_STALE_PRICE_DEVIATION:
            return False, f"stale_entry_price_deviation_{dev:.1%}"

    # Risk/Reward check on first target
    if not parsed.targets:
        return False, "missing_take_profit_targets"
    tp1 = parsed.targets[0]
    risk = abs(parsed.entry_price - parsed.stop_loss)
    reward = (tp1 - parsed.entry_price) if parsed.direction == "long" else (parsed.entry_price - tp1)
    if reward <= 0:
        return False, "invalid_target_wrong_side"
    rr = reward / risk if risk > 0 else 0.0
    if rr < MIN_RISK_REWARD_RATIO:
        return False, f"poor_risk_reward_{rr:.2f}_below_{MIN_RISK_REWARD_RATIO}"

    return True, None


def score_signal_with_strategies(
    session: Session,
    symbol: str | None,
    direction: str | None,
) -> tuple[str, str]:
    """Score external signal against registered strategies -> ('agree'|'disagree'|'neutral', reason)."""
    if not symbol or direction not in ("long", "short"):
        return "neutral", "Incomplete signal cannot be scored."

    rows = session.scalars(
        select(Candle)
        .where(
            Candle.symbol == symbol.upper(),
            Candle.market_type == MARKET_TYPE_FUTURES,
        )
        .order_by(Candle.open_time.desc())
        .limit(240)
    ).all()
    if len(rows) < 60:
        return "neutral", f"Insufficient local candle history for {symbol} ({len(rows)} bars)."

    rows_asc = list(reversed(rows))
    df = pd.DataFrame(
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
            for r in rows_asc
        ]
    )

    strats = discover_strategies()
    agree_names: list[str] = []
    disagree_names: list[str] = []
    for name, strat in strats.items():
        try:
            sig = strat.explain_latest(df)
            if sig.direction == direction:
                agree_names.append(name)
            elif sig.direction in ("long", "short"):
                disagree_names.append(name)
        except Exception:
            continue

    if len(agree_names) > len(disagree_names) and agree_names:
        return "agree", f"Agree ({len(agree_names)}/{len(strats)}): {', '.join(agree_names[:4])}"
    if len(disagree_names) > len(agree_names) and disagree_names:
        return "disagree", f"Disagree ({len(disagree_names)} opposite): {', '.join(disagree_names[:4])}"
    return "neutral", f"Mixed/flat across {len(strats)} strategies (agree={len(agree_names)}, opp={len(disagree_names)})."


def get_or_create_provider(
    session: Session, name: str, channel_id: str | None = None
) -> SignalProvider:
    clean = (name or "manual_paste").strip()[:120] or "manual_paste"
    prov = session.scalar(select(SignalProvider).where(SignalProvider.name == clean))
    if prov is None:
        prov = SignalProvider(name=clean, channel_id=channel_id, auto_trade_enabled=False)
        session.add(prov)
        session.flush()
    return prov


def ingest_and_paper_track_signal(
    session: Session,
    raw_text: str,
    source: str = "manual_paste",
    reference_price: float | None = None,
    is_liquid_coin: bool = True,
    channel_id: str | None = None,
    owner_user_id: int | None = None,
) -> ExternalSignal:
    """Parse, safety-check, strategy-score, and paper-track an external signal."""
    parsed = parse_signal_text(raw_text, source=source)

    # Auto-lookup reference price from latest closed candle if caller did not pass one
    ref_px = reference_price
    if ref_px is None and parsed.symbol:
        latest = session.scalar(
            select(Candle)
            .where(Candle.symbol == parsed.symbol, Candle.market_type == MARKET_TYPE_FUTURES)
            .order_by(Candle.open_time.desc())
            .limit(1)
        )
        if latest is not None:
            ref_px = float(latest.close)

    ok, reject_reason = validate_signal_safety(
        parsed, reference_price=ref_px, is_liquid_coin=is_liquid_coin
    )
    agreement, strat_reason = (
        score_signal_with_strategies(session, parsed.symbol, parsed.direction)
        if ok
        else ("neutral", f"Rejected before scoring: {reject_reason}")
    )

    prov = get_or_create_provider(session, parsed.source, channel_id=channel_id)
    prov.total_signals = int(prov.total_signals or 0) + 1
    prov.updated_at = datetime.now(timezone.utc)

    sig = ExternalSignal(
        provider_id=prov.id,
        owner_user_id=owner_user_id,
        raw_text=str(raw_text or "")[:2000],
        symbol=parsed.symbol,
        direction=parsed.direction,
        entry_price=parsed.entry_price,
        stop_loss=parsed.stop_loss,
        targets_json=parsed.targets,
        leverage=parsed.leverage,
        status="accepted_paper" if ok else "rejected_unsafe",
        reject_reason=reject_reason,
        strategy_agreement=agreement,
        strategy_reason=strat_reason,
    )
    session.add(sig)
    session.commit()
    session.refresh(sig)
    return sig


def close_paper_signal(
    session: Session,
    signal_id: int,
    exit_price: float,
    fee_roundtrip_pct: float = PAPER_ROUNDTRIP_FEE_PCT,
) -> ExternalSignal:
    """Close a paper-tracked signal at `exit_price`, recording win/loss net of fees (including losers!)."""
    sig = session.get(ExternalSignal, signal_id)
    if sig is None:
        raise ValueError(f"Signal {signal_id} not found.")
    if sig.status != "accepted_paper":
        raise ValueError(f"Signal {signal_id} is not open for paper tracking (status={sig.status}).")
    if sig.entry_price is None or sig.entry_price <= 0 or exit_price <= 0:
        raise ValueError("Invalid entry or exit price.")

    gross_ret = (
        (exit_price - sig.entry_price) / sig.entry_price
        if sig.direction == "long"
        else (sig.entry_price - exit_price) / sig.entry_price
    )
    net_ret = gross_ret - float(fee_roundtrip_pct)
    sig.paper_exit_price = float(exit_price)
    sig.paper_net_pnl_pct = round(net_ret, 6)
    sig.status = "closed_win" if net_ret > 0 else "closed_loss"
    sig.closed_at = datetime.now(timezone.utc)

    prov = session.get(SignalProvider, sig.provider_id)
    if prov is not None:
        prov.closed_signals = int(prov.closed_signals or 0) + 1
        if net_ret > 0:
            prov.wins = int(prov.wins or 0) + 1
        prov.net_pnl_after_fees = round(float(prov.net_pnl_after_fees or 0.0) + net_ret, 6)
        # Auto-revoke auto_trade_enabled if provider falls back to non-positive net PnL!
        if prov.net_pnl_after_fees <= 0.0:
            prov.auto_trade_enabled = False
        prov.updated_at = datetime.now(timezone.utc)

    session.commit()
    session.refresh(sig)
    return sig


def set_provider_auto_trade(
    session: Session, provider_id: int, enabled: bool
) -> SignalProvider:
    """Enable/disable auto-trading for a signal provider.

    HARD GATE: Never allows enabling until closed_signals >= 100 AND net_pnl_after_fees > 0.0.
    """
    prov = session.get(SignalProvider, provider_id)
    if prov is None:
        raise ValueError(f"Signal provider {provider_id} not found.")
    if enabled:
        if int(prov.closed_signals or 0) < MIN_PROVIDER_TRACKED_SIGNALS_FOR_AUTO:
            raise SafetyViolationError(
                f"Provider '{prov.name}' has only {prov.closed_signals}/{MIN_PROVIDER_TRACKED_SIGNALS_FOR_AUTO} "
                "closed paper-tracked signals. Auto-trading blocked."
            )
        if float(prov.net_pnl_after_fees or 0.0) <= 0.0:
            raise SafetyViolationError(
                f"Provider '{prov.name}' has non-positive net result after fees ({prov.net_pnl_after_fees:.4%}). "
                "Auto-trading blocked."
            )
    prov.auto_trade_enabled = bool(enabled)
    prov.updated_at = datetime.now(timezone.utc)
    session.commit()
    session.refresh(prov)
    return prov


def parse_telegram_channel_update(
    update: dict[str, Any],
    allowed_channel_ids: set[str],
) -> tuple[str, str, str] | None:
    """Safely extract (channel_id, provider_name, raw_text) ONLY from permitted Telegram channel posts
    where the bot was explicitly added by the channel owner. Returns None for unpermitted chats."""
    post = update.get("channel_post")
    if not isinstance(post, dict):
        return None
    chat = post.get("chat") or {}
    if chat.get("type") != "channel":
        return None
    cid = str(chat.get("id") or "")
    if not cid or cid not in allowed_channel_ids:
        return None
    text = str(post.get("text") or post.get("caption") or "").strip()
    if not text:
        return None
    title = str(chat.get("title") or chat.get("username") or f"tg_{cid}")[:120]
    return cid, title, text
