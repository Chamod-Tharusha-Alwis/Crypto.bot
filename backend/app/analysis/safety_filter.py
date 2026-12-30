"""Market Safety Filter returning TRADE, REDUCE, or PAUSE with exact reasons.

Hard invariants:
- PAUSE blocks NEW entries ONLY; existing exchange/broker stop-losses ALWAYS stay active.
- Untrusted news can ONLY tighten safety (REDUCE or PAUSE); it can NEVER loosen limits,
  change settings, or trigger orders.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.analysis.macro_calendar import check_macro_release_window
from app.analysis.news import (
    NewsFeedSnapshot,
    compute_incident_fingerprint,
    extract_affected_coins_and_scope,
    extract_incident_datetime,
    filter_recent_items,
)
from app.db.models import MarketSafetyDecision
from app.observability.alerts import dispatch_alert
from app.observability.logging import record_system_log

DECISION_TRADE = "TRADE"
DECISION_REDUCE = "REDUCE"
DECISION_PAUSE = "PAUSE"

# In-memory monotonic registry of first-seen timestamps per incident fingerprint.
# Repeated stories about the same incident NEVER push first_seen forward, so events
# reliably expire 24h after the incident / first report date.
_INCIDENT_FIRST_SEEN: dict[str, datetime] = {}


def reset_incident_first_seen_cache() -> None:
    """Clear in-memory incident first-seen registry (used in unit tests)."""
    _INCIDENT_FIRST_SEEN.clear()


def load_incident_first_seen_from_db(session: Session, lookback_days: int = 7) -> dict[str, datetime]:
    """Hydrate incident first-seen timestamps from recent persisted MarketSafetyDecision rows."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    rows = list(
        session.scalars(
            select(MarketSafetyDecision)
            .where(MarketSafetyDecision.evaluated_at >= cutoff)
            .order_by(MarketSafetyDecision.evaluated_at.asc())
        ).all()
    )
    registry: dict[str, datetime] = dict(_INCIDENT_FIRST_SEEN)
    for r in rows:
        for h in (r.severe_headlines_json or []):
            if not isinstance(h, dict):
                continue
            fp = h.get("fingerprint")
            fs_raw = h.get("first_seen_utc") or h.get("published_utc")
            if not fp or not fs_raw:
                continue
            try:
                dt = datetime.fromisoformat(str(fs_raw).replace("Z", "+00:00"))
                dt = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            except Exception:
                continue
            if fp not in registry or dt < registry[fp]:
                registry[fp] = dt
    _INCIDENT_FIRST_SEEN.update(registry)
    return registry


@dataclass(frozen=True)
class SafetyFilterThresholds:
    max_market_data_age_minutes: float = 90.0
    max_news_age_minutes: float = 60.0
    pause_atr_pct: float = 0.04  # 4% hourly ATR -> extreme volatility PAUSE
    reduce_atr_pct: float = 0.025  # 2.5% hourly ATR -> elevated volatility REDUCE
    pause_atr_zscore: float = 3.5
    reduce_atr_zscore: float = 2.2
    pause_single_bar_move: float = 0.05  # 5% single 1h candle shock -> PAUSE
    news_lookback_hours: int = 24  # Expire news 24h after incident / first report date


@dataclass(frozen=True)
class SafetyFilterDecision:
    decision: str  # "TRADE", "REDUCE", "PAUSE"
    size_multiplier: float  # 1.0, 0.5, 0.0
    reasons: list[str]
    active_stop_losses_preserved: bool = True  # Always True: PAUSE never cancels/disables stops
    evaluated_at_utc: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    macro_event: str | None = None
    severe_headlines: list[dict[str, str]] = field(default_factory=list)
    volatility_metrics: dict[str, float] = field(default_factory=dict)
    data_freshness: dict[str, object] = field(default_factory=dict)
    paused_symbols: list[str] = field(default_factory=list)
    paused_symbol_reasons: dict[str, list[str]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "decision": self.decision,
            "size_multiplier": self.size_multiplier,
            "reasons": self.reasons,
            "active_stop_losses_preserved": self.active_stop_losses_preserved,
            "evaluated_at_utc": self.evaluated_at_utc.isoformat(),
            "macro_event": self.macro_event,
            "severe_headlines": self.severe_headlines,
            "volatility_metrics": self.volatility_metrics,
            "data_freshness": self.data_freshness,
            "paused_symbols": self.paused_symbols,
            "paused_symbol_reasons": self.paused_symbol_reasons,
        }


def evaluate_market_safety(
    now_utc: datetime,
    latest_candle_close_utc: datetime | None,
    atr_pct_14: float | None = None,
    atr_zscore_72: float | None = None,
    last_bar_abs_return: float | None = None,
    news_snapshot: NewsFeedSnapshot | None = None,
    mtf_trend_bias: int | None = None,
    proposed_side: str | None = None,
    thresholds: SafetyFilterThresholds = SafetyFilterThresholds(),
    target_symbol: str | None = None,
    incident_first_seen: dict[str, datetime] | None = None,
) -> SafetyFilterDecision:
    """Evaluate macro calendar, untrusted RSS news, extreme volatility, and data freshness.

    Hard rules:
    - Single-coin hack pauses ONLY the affected coin(s) (`paused_symbols`).
    - Another exchange's hack triggers REDUCE (50% size, 1x leverage), NOT PAUSE.
    - Binance or market-wide emergencies trigger PAUSE.
    - Incidents age from incident date & first report date; expire after 24h and repeated
      stories NEVER restart the 24h clock.
    """
    now = now_utc.astimezone(timezone.utc) if now_utc.tzinfo else now_utc.replace(tzinfo=timezone.utc)
    pause_reasons: list[str] = []
    reduce_reasons: list[str] = []
    severe_headlines: list[dict[str, str]] = []
    global_severe_headlines: list[dict[str, str]] = []
    other_exchange_headlines: list[dict[str, str]] = []
    paused_symbol_reasons: dict[str, list[str]] = {}
    expired_incidents_ignored: list[str] = []
    norm_target = target_symbol.upper().strip() if target_symbol else None
    seen_registry = incident_first_seen if incident_first_seen is not None else _INCIDENT_FIRST_SEEN
    expiry_delta = timedelta(hours=thresholds.news_lookback_hours)

    # 1. Market data staleness check -> PAUSE if stale or missing
    market_age_min: float | None = None
    if latest_candle_close_utc is None:
        pause_reasons.append("Market data missing (no closed candles available).")
    else:
        c_close = (
            latest_candle_close_utc.astimezone(timezone.utc)
            if latest_candle_close_utc.tzinfo
            else latest_candle_close_utc.replace(tzinfo=timezone.utc)
        )
        market_age_min = (now - c_close).total_seconds() / 60.0
        if market_age_min > thresholds.max_market_data_age_minutes:
            pause_reasons.append(
                f"Stale market data: latest closed candle is {market_age_min:.1f}m old "
                f"(limit {thresholds.max_market_data_age_minutes:.0f}m)."
            )

    # 2. Official US Macro calendar check (FOMC, US CPI, US Jobs)
    macro = check_macro_release_window(now)
    if macro.action == "PAUSE":
        pause_reasons.append(macro.reason)
    elif macro.action == "REDUCE":
        reduce_reasons.append(macro.reason)

    # 3. Untrusted RSS news freshness & severe hack/regulation check
    news_age_min: float | None = None
    feeds_ok = 0
    feeds_failed = 0
    if news_snapshot is None:
        pause_reasons.append("News feed snapshot missing (stale news data).")
    else:
        fetched = (
            news_snapshot.fetched_at_utc.astimezone(timezone.utc)
            if news_snapshot.fetched_at_utc.tzinfo
            else news_snapshot.fetched_at_utc.replace(tzinfo=timezone.utc)
        )
        news_age_min = (now - fetched).total_seconds() / 60.0
        feeds_ok = len(news_snapshot.feeds_succeeded)
        feeds_failed = len(news_snapshot.feeds_failed)

        if feeds_ok == 0:
            pause_reasons.append(
                f"All RSS news feeds unreachable ({list(news_snapshot.feeds_failed.keys())})."
            )
        elif news_age_min > thresholds.max_news_age_minutes:
            pause_reasons.append(
                f"Stale news data: last RSS fetch was {news_age_min:.1f}m ago "
                f"(limit {thresholds.max_news_age_minutes:.0f}m)."
            )
        elif feeds_failed > 0:
            reduce_reasons.append(
                f"Partial RSS feed outage ({list(news_snapshot.feeds_failed.keys())}); remaining feeds healthy."
            )

        # Inspect all items and age strictly from incident date + earliest first report date
        recent_caution: list[object] = []
        for item in news_snapshot.items:
            inc_dt = item.incident_utc or extract_incident_datetime(
                item.title, item.summary, item.published_utc, now
            )
            pub_dt = (
                item.published_utc.astimezone(timezone.utc)
                if (item.published_utc and item.published_utc.tzinfo)
                else (item.published_utc.replace(tzinfo=timezone.utc) if item.published_utc else None)
            )
            base_dt = min([d for d in (inc_dt, pub_dt) if d is not None], default=now)

            if item.severity in ("SEVERE_HACK", "SEVERE_REGULATION"):
                item_scope = item.scope
                item_syms = item.affected_symbols
                if item.severity == "SEVERE_HACK" and item_scope == "global" and not item_syms:
                    item_scope, item_syms = extract_affected_coins_and_scope(
                        item.title, item.summary, item.severity
                    )
                fp = item.fingerprint or compute_incident_fingerprint(
                    item.title, item.summary, item_scope, item_syms, item.severity
                )
                # Monotonic first_seen_utc: repeated stories NEVER move first_seen forward!
                prev_seen = seen_registry.get(fp)
                if prev_seen is not None:
                    prev_utc = prev_seen.astimezone(timezone.utc) if prev_seen.tzinfo else prev_seen.replace(tzinfo=timezone.utc)
                    first_seen = min(prev_utc, base_dt)
                else:
                    first_seen = base_dt
                seen_registry[fp] = first_seen

                # Expire strictly after 24h from incident / first report date
                if (now - first_seen) > expiry_delta:
                    expired_incidents_ignored.append(
                        f"{fp} (started {first_seen.isoformat()}, expired >{thresholds.news_lookback_hours}h)"
                    )
                    continue

                entry = {
                    "source": item.source,
                    "severity": item.severity,
                    "scope": item_scope,
                    "affected_symbols": ",".join(item_syms),
                    "fingerprint": fp,
                    "first_seen_utc": first_seen.isoformat(),
                    "title": item.title,
                    "published_utc": pub_dt.isoformat() if pub_dt else "",
                }
                severe_headlines.append(entry)
                if item_scope == "coin" and item_syms:
                    coin_reason = f"Single-coin hack ({item.source}): {item.title}"
                    for c_sym in item_syms:
                        paused_symbol_reasons.setdefault(c_sym, []).append(coin_reason)
                elif item_scope == "other_exchange":
                    other_exchange_headlines.append(entry)
                else:
                    global_severe_headlines.append(entry)
            elif item.severity == "CAUTION":
                if (now - base_dt) <= expiry_delta:
                    recent_caution.append(item)

        if global_severe_headlines:
            top = global_severe_headlines[0]
            pause_reasons.append(
                f"Severe news ({top['severity']} from {top['source']}): {top['title']}"
            )
        elif norm_target and norm_target in paused_symbol_reasons:
            pause_reasons.append(paused_symbol_reasons[norm_target][0])
        elif other_exchange_headlines:
            top_ex = other_exchange_headlines[0]
            reduce_reasons.append(
                f"Other-exchange hack REDUCE ({top_ex['source']}): {top_ex['title']}"
            )
        elif recent_caution:
            c0 = recent_caution[0]
            reduce_reasons.append(
                f"Caution news ({getattr(c0, 'source', 'rss')}): {getattr(c0, 'title', '')}"
            )

    # 4. Extreme volatility check
    vol_metrics: dict[str, float] = {}
    if atr_pct_14 is not None:
        vol_metrics["atr_pct_14"] = round(float(atr_pct_14), 6)
        if atr_pct_14 >= thresholds.pause_atr_pct:
            pause_reasons.append(
                f"Extreme volatility: ATR%={atr_pct_14:.2%} >= {thresholds.pause_atr_pct:.2%}."
            )
        elif atr_pct_14 >= thresholds.reduce_atr_pct:
            reduce_reasons.append(
                f"Elevated volatility: ATR%={atr_pct_14:.2%} >= {thresholds.reduce_atr_pct:.2%}."
            )
    if atr_zscore_72 is not None:
        vol_metrics["atr_zscore_72"] = round(float(atr_zscore_72), 4)
        if atr_zscore_72 >= thresholds.pause_atr_zscore:
            pause_reasons.append(
                f"Extreme volatility shock: ATR z-score={atr_zscore_72:.2f} >= {thresholds.pause_atr_zscore:.1f}."
            )
        elif atr_zscore_72 >= thresholds.reduce_atr_zscore:
            reduce_reasons.append(
                f"Elevated volatility z-score={atr_zscore_72:.2f} >= {thresholds.reduce_atr_zscore:.1f}."
            )
    if last_bar_abs_return is not None:
        vol_metrics["last_bar_abs_return"] = round(float(last_bar_abs_return), 6)
        if abs(last_bar_abs_return) >= thresholds.pause_single_bar_move:
            pause_reasons.append(
                f"Extreme 1h price shock: |ret_1|={abs(last_bar_abs_return):.2%} >= {thresholds.pause_single_bar_move:.2%}."
            )

    # 5. Higher-timeframe (4h/daily) trend conflict -> REDUCE
    if mtf_trend_bias is not None and proposed_side is not None:
        side_sign = 1 if proposed_side.lower() == "long" else -1
        if mtf_trend_bias != 0 and mtf_trend_bias != side_sign:
            reduce_reasons.append(
                f"Higher-timeframe (4h/daily) trend conflict: bias={mtf_trend_bias:+d} vs side={proposed_side}."
            )

    paused_symbols = sorted(paused_symbol_reasons.keys())
    freshness = {
        "market_age_minutes": round(market_age_min, 2) if market_age_min is not None else None,
        "news_age_minutes": round(news_age_min, 2) if news_age_min is not None else None,
        "feeds_succeeded": feeds_ok,
        "feeds_failed": feeds_failed,
        "paused_symbols": paused_symbols,
        "paused_symbol_reasons": paused_symbol_reasons,
        "expired_incidents_ignored": expired_incidents_ignored[:10],
    }

    if pause_reasons:
        return SafetyFilterDecision(
            decision=DECISION_PAUSE,
            size_multiplier=0.0,
            reasons=pause_reasons,
            active_stop_losses_preserved=True,
            evaluated_at_utc=now,
            macro_event=macro.event.title if macro.event else None,
            severe_headlines=severe_headlines[:5],
            volatility_metrics=vol_metrics,
            data_freshness=freshness,
            paused_symbols=paused_symbols,
            paused_symbol_reasons=paused_symbol_reasons,
        )
    if reduce_reasons:
        return SafetyFilterDecision(
            decision=DECISION_REDUCE,
            size_multiplier=0.5,
            reasons=reduce_reasons,
            active_stop_losses_preserved=True,
            evaluated_at_utc=now,
            macro_event=macro.event.title if macro.event else None,
            severe_headlines=severe_headlines[:5],
            volatility_metrics=vol_metrics,
            data_freshness=freshness,
            paused_symbols=paused_symbols,
            paused_symbol_reasons=paused_symbol_reasons,
        )
    trade_reasons = ["All macro, news, volatility, and data freshness checks passed."]
    if paused_symbols:
        trade_reasons.append(
            f"Single-coin hack pause active ONLY for: {', '.join(paused_symbols)} (other coins unaffected)."
        )
    return SafetyFilterDecision(
        decision=DECISION_TRADE,
        size_multiplier=1.0,
        reasons=trade_reasons,
        active_stop_losses_preserved=True,
        evaluated_at_utc=now,
        macro_event=macro.event.title if macro.event else None,
        severe_headlines=severe_headlines[:5],
        volatility_metrics=vol_metrics,
        data_freshness=freshness,
        paused_symbols=paused_symbols,
        paused_symbol_reasons=paused_symbol_reasons,
    )


def persist_and_notify_safety_decision(
    session: Session,
    decision: SafetyFilterDecision,
    symbol: str = "PORTFOLIO",
    notify_email: bool = True,
) -> MarketSafetyDecision:
    """Persist safety filter decision to PostgreSQL and dispatch email alert on PAUSE/REDUCE."""
    row = MarketSafetyDecision(
        symbol=symbol.upper().strip(),
        decision=decision.decision,
        size_multiplier=decision.size_multiplier,
        reasons_json=decision.reasons,
        active_stop_losses_preserved=True,
        macro_event=decision.macro_event,
        severe_headlines_json=decision.severe_headlines,
        volatility_metrics_json=decision.volatility_metrics,
        data_freshness_json=decision.data_freshness,
        evaluated_at=decision.evaluated_at_utc,
    )
    session.add(row)
    session.commit()
    session.refresh(row)

    reasons_txt = "; ".join(decision.reasons)
    log_level = "WARNING" if decision.decision == DECISION_PAUSE else "INFO"
    record_system_log(
        session,
        log_level,
        "market_safety_filter",
        f"[{decision.decision}] {symbol}: {reasons_txt} (stop-losses preserved: True)",
    )

    if notify_email and decision.decision in (DECISION_PAUSE, DECISION_REDUCE):
        sev = "WARNING" if decision.decision == DECISION_PAUSE else "INFO"
        dispatch_alert(
            session,
            severity=sev,
            category=f"safety_filter_{decision.decision.lower()}",
            message=(
                f"Market Safety Filter Decision: {decision.decision} (size_multiplier={decision.size_multiplier})\n"
                f"Target: {symbol}\n"
                f"Reasons: {reasons_txt}\n"
                f"Existing Stop-Losses: ACTIVE & PRESERVED (new entries {'PAUSED' if decision.decision == DECISION_PAUSE else 'REDUCED'})."
            ),
        )
    return row
