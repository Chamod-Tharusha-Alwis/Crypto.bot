"""Phase 5: Comprehensive Profit Reports (filtered by date, bot, strategy, coin, direction)
with TP hits, SL hits, Early Exits, Manual Closes, Win Rate, PF, Max DD, Equity Curve, and CSV export."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
import io
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.live_market import fetch_demo_mark_prices
from app.api.performance import resolve_date_range
from app.db.models import Trade, TradingSettings
from app.safety import ACCOUNT_ENV_DEMO


def _ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def classify_exit_bucket(reason: str | None) -> str:
    """Classify a closed trade's exit reason into tp | sl | early_exit | manual | other."""
    r = (reason or "").strip().lower()
    if any(k in r for k in ("take_profit", "tp_hit", "tp_filled", "target_hit")):
        return "tp"
    if any(k in r for k in ("stop_loss", "sl_hit", "sl_filled", "liquidat")):
        return "sl"
    if any(k in r for k in ("early_exit", "suspicious", "time_limit", "max_hold", "opposite_signal", "safety_pause")):
        return "early_exit"
    if any(k in r for k in ("manual", "emergency_close", "dashboard_close")):
        return "manual"
    return "other"


def get_profit_report(
    session: Session,
    range_key: str = "30d",
    from_str: str | None = None,
    to_str: str | None = None,
    account_env: str = ACCOUNT_ENV_DEMO,
    bot_id: str | None = None,
    strategy: str | None = None,
    coin: str | None = None,
    direction: str | None = None,
    now_utc: datetime | None = None,
    mark_prices_override: dict[str, float] | None = None,
    owner_user_id: int | None = None,
    is_admin: bool = True,
) -> dict[str, Any]:
    """Generate a unified profit report whose numbers agree 1:1 with Overview & History."""
    now = _ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    rk_raw = (range_key or "30d").strip().lower()
    if rk_raw == "all":
        start_dt = datetime(2020, 1, 1, tzinfo=timezone.utc)
        end_dt = now
        env = (account_env or ACCOUNT_ENV_DEMO).strip().lower()
        rk = "all"
    else:
        rk, start_dt, end_dt, env = resolve_date_range(
            range_key=rk_raw,
            from_str=from_str,
            to_str=to_str,
            account_env=account_env,
            now_utc=now,
        )

    stmt = (
        select(Trade)
        .where(
            Trade.account_env == env,
            Trade.opened_at >= start_dt,
            Trade.opened_at <= end_dt,
        )
        .order_by(Trade.opened_at.asc())
    )
    if not is_admin and owner_user_id is not None:
        stmt = stmt.where(Trade.owner_user_id == owner_user_id)
    all_trades = list(session.scalars(stmt).all())

    coin_u = coin.strip().upper() if coin and coin.strip() else None
    dir_l = direction.strip().lower() if direction and direction.strip().lower() in ("long", "short") else None
    strat_l = strategy.strip().lower() if strategy and strategy.strip() else None
    bot_l = bot_id.strip().upper() if bot_id and bot_id.strip() else None

    filtered: list[Trade] = []
    for t in all_trades:
        if coin_u and t.symbol.upper() != coin_u:
            continue
        if dir_l and t.side.lower() != dir_l:
            continue
        if bot_l:
            # Match either symbol:market_type or symbol or ALL_MARKET_AI (all futures)
            key_full = f"{t.symbol.upper()}:{t.market_type.upper()}"
            if bot_l not in (key_full, t.symbol.upper()) and not (
                bot_l.startswith("ALL_MARKET_AI") and t.market_type == "usdtm_futures"
            ):
                continue
        if strat_l:
            t_strat = (getattr(t, "strategy_name", None) or "").lower()
            if strat_l not in t_strat:
                continue
        filtered.append(t)

    closed = [t for t in filtered if t.status == "closed"]
    opened = [t for t in filtered if t.status == "open"]
    pending_closed = [
        t for t in closed if getattr(t, "accounting_status", "reconciled") == "pending" or t.pnl is None or t.exit_price is None
    ]
    reconciled_closed = [t for t in closed if t not in pending_closed]

    mark_map: dict[str, float] = {}
    if opened:
        if mark_prices_override is not None:
            mark_map = dict(mark_prices_override)
        elif env == ACCOUNT_ENV_DEMO:
            fut_syms = sorted({t.symbol for t in opened if t.market_type == "usdtm_futures"})
            if fut_syms:
                try:
                    mark_map = fetch_demo_mark_prices(fut_syms)
                except Exception:
                    mark_map = {}

    unrealized_pnl = 0.0
    for t in opened:
        mk = mark_map.get(t.symbol) or float(t.entry_price)
        raw = (mk - float(t.entry_price)) * float(t.qty) if t.side == "long" else (float(t.entry_price) - mk) * float(t.qty)
        unrealized_pnl += raw - float(t.fee or 0.0) - float(t.funding_paid or 0.0)

    net_profit = sum(float(t.pnl) for t in reconciled_closed if t.pnl is not None)
    total_fees = sum(float(t.fee or 0.0) for t in filtered)
    total_funding = sum(float(t.funding_paid or 0.0) for t in filtered)
    gross_profit = net_profit + sum(
        float(t.fee or 0.0) + float(t.slippage or 0.0) + float(t.funding_paid or 0.0)
        for t in reconciled_closed
    )

    tp_count, tp_gained = 0, 0.0
    sl_count, sl_lost = 0, 0.0
    early_count, early_pnl = 0, 0.0
    manual_count, manual_pnl = 0, 0.0
    other_count, other_pnl = 0, 0.0

    for t in reconciled_closed:
        p = float(t.pnl or 0.0)
        bucket = classify_exit_bucket(t.reason)
        if bucket == "tp":
            tp_count += 1
            tp_gained += p
        elif bucket == "sl":
            sl_count += 1
            sl_lost += p
        elif bucket == "early_exit":
            early_count += 1
            early_pnl += p
        elif bucket == "manual":
            manual_count += 1
            manual_pnl += p
        else:
            other_count += 1
            other_pnl += p

    wins = [float(t.pnl or 0.0) for t in reconciled_closed if float(t.pnl or 0.0) > 0]
    losses = [float(t.pnl or 0.0) for t in reconciled_closed if float(t.pnl or 0.0) < 0]
    win_rate = (len(wins) / len(reconciled_closed)) if reconciled_closed else 0.0
    avg_win = (sum(wins) / len(wins)) if wins else 0.0
    avg_loss = (sum(losses) / len(losses)) if losses else 0.0
    gross_w = sum(wins)
    gross_l = abs(sum(losses))
    profit_factor = (gross_w / gross_l) if gross_l > 0 else (99.0 if gross_w > 0 else 0.0)

    # Consistent realized equity curve & max drawdown using simulated capital base
    ts_row = session.get(TradingSettings, 1)
    start_cap = float(ts_row.simulated_capital_usdt) if ts_row else 100.0
    eq_val = start_cap
    peak = start_cap
    cum_pnl = 0.0
    max_dd = 0.0
    equity_curve: list[dict[str, Any]] = []
    ordered_closed = sorted(closed, key=lambda t: _ensure_utc(t.closed_at or t.opened_at))
    for t in ordered_closed:
        cum_pnl += float(t.pnl or 0.0)
        eq_val = start_cap + cum_pnl
        peak = max(peak, eq_val)
        dd = ((peak - eq_val) / peak) if peak > 0 else 0.0
        max_dd = max(max_dd, dd)
        equity_curve.append(
            {
                "timestamp": _ensure_utc(t.closed_at or t.opened_at).isoformat(),
                "equity": round(eq_val, 4),
                "cumulative_pnl_usdt": round(cum_pnl, 4),
                "drawdown_pct": round(dd, 6),
            }
        )

    # Per-strategy net PnL breakdown (Phase 6: separated per strategy + unproven experimental flag!)
    strat_buckets: dict[str, list[Trade]] = {}
    for t in reconciled_closed:
        sname = (getattr(t, "strategy_name", None) or "").strip() or "legacy"
        strat_buckets.setdefault(sname, []).append(t)
    by_strategy: list[dict[str, Any]] = []
    for sname, slist in sorted(strat_buckets.items()):
        s_net = sum(float(x.pnl or 0.0) for x in slist)
        s_fees = sum(float(x.fee or 0.0) for x in slist)
        s_fund = sum(float(x.funding_paid or 0.0) for x in slist)
        s_wins = [float(x.pnl or 0.0) for x in slist if float(x.pnl or 0.0) > 0]
        s_losses = [float(x.pnl or 0.0) for x in slist if float(x.pnl or 0.0) < 0]
        s_gw = sum(s_wins)
        s_gl = abs(sum(s_losses))
        s_pf = (s_gw / s_gl) if s_gl > 0 else (99.0 if s_gw > 0 else 0.0)
        is_unproven = any(
            k in sname.lower() for k in ("experimental", "fallback", "legacy", "test_demo")
        )
        by_strategy.append(
            {
                "strategy_name": sname,
                "unproven": is_unproven,
                "trades": len(slist),
                "wins": len(s_wins),
                "losses": len(s_losses),
                "win_rate": round(len(s_wins) / len(slist), 4) if slist else 0.0,
                "net_pnl_usdt": round(s_net, 4),
                "fees_usdt": round(s_fees, 4),
                "funding_usdt": round(s_fund, 4),
                "profit_factor": round(s_pf, 4),
            }
        )

    rows = [
        {
            "id": t.id,
            "symbol": t.symbol,
            "market_type": t.market_type,
            "side": t.side,
            "leverage": t.selected_leverage or t.leverage,
            "qty": t.qty,
            "entry_price": t.entry_price,
            "exit_price": t.exit_price,
            "fee": round(float(t.fee or 0.0), 4),
            "funding_paid": round(float(t.funding_paid or 0.0), 4),
            "pnl": round(float(t.pnl), 4) if t.pnl is not None else None,
            "accounting_status": (
                "pending"
                if (getattr(t, "accounting_status", "reconciled") == "pending" or t.exit_price is None or t.pnl is None)
                else getattr(t, "accounting_status", "reconciled")
            ),
            "unproven": any(
                k in ((getattr(t, "strategy_name", None) or "").lower())
                for k in ("experimental", "fallback", "legacy", "test_demo")
            ),
            "exit_bucket": classify_exit_bucket(t.reason),
            "reason": t.reason,
            "strategy_name": getattr(t, "strategy_name", None) or "legacy",
            "opened_at": _ensure_utc(t.opened_at).isoformat() if t.opened_at else None,
            "closed_at": _ensure_utc(t.closed_at).isoformat() if t.closed_at else None,
        }
        for t in reversed(ordered_closed)
    ]

    return {
        "account_env": env,
        "range": rk,
        "from_utc": start_dt.isoformat(),
        "to_utc": end_dt.isoformat(),
        "filters": {
            "bot": bot_id,
            "strategy": strategy,
            "coin": coin_u,
            "direction": dir_l or "all",
        },
        "summary": {
            "net_profit_usdt": round(net_profit, 4),
            "gross_profit_usdt": round(gross_profit, 4),
            "unrealized_pnl_usdt": round(unrealized_pnl, 4),
            "total_fees_usdt": round(total_fees, 4),
            "total_funding_usdt": round(total_funding, 4),
            "closed_trades": len(closed),
            "pending_trades": len(pending_closed),
            "open_trades": len(opened),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": round(win_rate, 4),
            "avg_win_usdt": round(avg_win, 4),
            "avg_loss_usdt": round(avg_loss, 4),
            "profit_factor": round(profit_factor, 4),
            "max_drawdown_pct": round(max_dd, 6),
        },
        "by_strategy": by_strategy,
        "breakdown": {
            "take_profit_hits": {"count": tp_count, "total_gained_usdt": round(tp_gained, 4)},
            "stop_loss_hits": {"count": sl_count, "total_lost_usdt": round(sl_lost, 4)},
            "early_exits": {"count": early_count, "net_pnl_usdt": round(early_pnl, 4)},
            "manual_closes": {"count": manual_count, "net_pnl_usdt": round(manual_pnl, 4)},
            "other_closes": {"count": other_count, "net_pnl_usdt": round(other_pnl, 4)},
        },
        "equity_curve": equity_curve,
        "trades": rows,
    }


def render_profit_report_csv(report: dict[str, Any]) -> str:
    """Serialize profit report trade rows to RFC-4180 CSV."""
    buf = io.StringIO()
    cols = [
        "id",
        "symbol",
        "market_type",
        "side",
        "leverage",
        "qty",
        "entry_price",
        "exit_price",
        "fee",
        "funding_paid",
        "pnl",
        "exit_bucket",
        "reason",
        "strategy_name",
        "opened_at",
        "closed_at",
    ]
    writer = csv.DictWriter(buf, fieldnames=cols)
    writer.writeheader()
    for r in report.get("trades") or []:
        writer.writerow({k: r.get(k, "") for k in cols})
    return buf.getvalue()
