"""Daily 20:00 Asia/Colombo summary email report generator and Resend dispatcher (DEMO ONLY).

Always sends at 20:00 Asia/Colombo even when 0 trades occurred.
Includes: PnL after fees/slippage/funding, coins traded, entries/exits, open positions,
win rate, balance/equity, drawdown, PAUSE/REDUCE reasons, errors, and active model versions.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import (
    Alert,
    BotState,
    EquitySnapshot,
    MarketSafetyDecision,
    ModelVersion,
    SystemLog,
    Trade,
)
from app.observability.alerts import RESEND_EMAILS_URL, dispatch_alert
from app.observability.logging import record_system_log, redact_text

COLOMBO_TZ = ZoneInfo("Asia/Colombo")


def build_daily_report_data(
    session: Session,
    now_utc: datetime | None = None,
    window_hours: int = 24,
) -> dict[str, object]:
    """Aggregate the last 24h (or Colombo trading day) metrics for the daily email."""
    now = now_utc.astimezone(timezone.utc) if now_utc else datetime.now(timezone.utc)
    since = now - timedelta(hours=window_hours)
    now_colombo = now.astimezone(COLOMBO_TZ)

    # 1. Trades opened or closed in the reporting window
    recent_trades = list(
        session.scalars(
            select(Trade)
            .where((Trade.opened_at >= since) | (Trade.closed_at >= since))
            .order_by(Trade.opened_at.asc())
        ).all()
    )
    open_positions = list(
        session.scalars(
            select(Trade).where(Trade.status == "open").order_by(Trade.opened_at.asc())
        ).all()
    )

    closed_window = [t for t in recent_trades if t.status == "closed" and t.pnl is not None]
    net_pnl_after_fees = sum(float(t.pnl or 0.0) for t in closed_window)
    total_fees = sum(float(t.fee or 0.0) for t in recent_trades)
    total_slippage = sum(float(t.slippage or 0.0) for t in recent_trades)
    total_funding = sum(float(t.funding_paid or 0.0) for t in recent_trades)
    wins = sum(1 for t in closed_window if (t.pnl or 0.0) > 0)
    win_rate = (wins / len(closed_window)) if closed_window else 0.0
    coins_traded = sorted({f"{t.symbol} ({t.market_type})" for t in recent_trades})

    # 2. Latest balance / equity & max drawdown
    eq_snaps = list(
        session.scalars(
            select(EquitySnapshot).order_by(EquitySnapshot.timestamp.desc()).limit(200)
        ).all()
    )
    latest_eq_by_key: dict[tuple[str, str], EquitySnapshot] = {}
    for snap in eq_snaps:
        key = (snap.symbol, snap.market_type)
        if key not in latest_eq_by_key:
            latest_eq_by_key[key] = snap

    total_balance = sum(float(s.balance) for s in latest_eq_by_key.values())
    total_equity = sum(float(s.equity) for s in latest_eq_by_key.values())
    max_drawdown_pct = max((float(s.drawdown_pct) for s in eq_snaps), default=0.0)
    current_drawdown_pct = max(
        (float(s.drawdown_pct) for s in latest_eq_by_key.values()), default=0.0
    )

    # 3. Safety filter PAUSE / REDUCE decisions in window
    safety_rows = list(
        session.scalars(
            select(MarketSafetyDecision)
            .where(MarketSafetyDecision.evaluated_at >= since)
            .order_by(MarketSafetyDecision.evaluated_at.desc())
            .limit(25)
        ).all()
    )
    pause_reasons = [
        {
            "time_utc": r.evaluated_at.isoformat(),
            "symbol": r.symbol,
            "decision": r.decision,
            "reasons": r.reasons_json,
        }
        for r in safety_rows
        if r.decision in ("PAUSE", "REDUCE")
    ]

    # 4. Errors & critical alerts in window
    error_logs = list(
        session.scalars(
            select(SystemLog)
            .where(
                SystemLog.created_at >= since,
                SystemLog.level.in_(["ERROR", "CRITICAL"]),
            )
            .order_by(SystemLog.created_at.desc())
            .limit(25)
        ).all()
    )
    kill_alerts = list(
        session.scalars(
            select(Alert)
            .where(
                Alert.created_at >= since,
                Alert.severity.in_(["ERROR", "CRITICAL"]),
            )
            .order_by(Alert.created_at.desc())
            .limit(25)
        ).all()
    )

    # 5. Active model versions & bot states
    bots = list(session.scalars(select(BotState).order_by(BotState.symbol, BotState.market_type)).all())
    model_map = {m.id: m for m in session.scalars(select(ModelVersion)).all()}
    active_models = [
        {
            "symbol": b.symbol,
            "market_type": b.market_type,
            "running": b.running,
            "execution_mode": b.execution_mode,
            "kill_switch": b.kill_switch_triggered,
            "model_version": model_map[b.active_model_id].version_tag
            if b.active_model_id in model_map
            else "none",
            "approved_for_auto": bool(model_map[b.active_model_id].approved_for_auto)
            if b.active_model_id in model_map
            else False,
        }
        for b in bots
    ]

    return {
        "report_time_colombo": now_colombo.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "report_time_utc": now.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "mode": "DEMO / PAPER ONLY (Real money permanently disabled)",
        "net_pnl_after_fees": round(net_pnl_after_fees, 4),
        "total_fees": round(total_fees, 4),
        "total_slippage": round(total_slippage, 4),
        "total_funding_paid": round(total_funding, 4),
        "coins_traded": coins_traded,
        "trade_count_24h": len(recent_trades),
        "closed_trade_count_24h": len(closed_window),
        "win_rate": round(win_rate, 4),
        "balance": round(total_balance, 4),
        "equity": round(total_equity, 4),
        "current_drawdown_pct": round(current_drawdown_pct, 6),
        "max_drawdown_pct": round(max_drawdown_pct, 6),
        "trades": [
            {
                "id": t.id,
                "symbol": t.symbol,
                "market_type": t.market_type,
                "side": t.side,
                "leverage": t.leverage,
                "selected_leverage": t.selected_leverage or t.leverage,
                "coin_exchange_max_leverage": t.coin_exchange_max_leverage,
                "leverage_reason": t.leverage_reason,
                "qty": t.qty,
                "entry_price": t.entry_price,
                "exit_price": t.exit_price,
                "stop_loss": t.stop_loss,
                "fee": t.fee,
                "funding_paid": t.funding_paid,
                "pnl": t.pnl,
                "status": t.status,
                "reason": t.reason,
            }
            for t in recent_trades
        ],
        "open_positions": [
            {
                "id": p.id,
                "symbol": p.symbol,
                "market_type": p.market_type,
                "side": p.side,
                "leverage": p.leverage,
                "selected_leverage": p.selected_leverage or p.leverage,
                "coin_exchange_max_leverage": p.coin_exchange_max_leverage,
                "leverage_reason": p.leverage_reason,
                "qty": p.qty,
                "entry_price": p.entry_price,
                "stop_loss": p.stop_loss,
                "take_profit": p.take_profit,
                "liquidation_price": p.liquidation_price,
                "stop_order_id": p.stop_order_id,
            }
            for p in open_positions
        ],
        "pause_reasons": pause_reasons,
        "errors": [
            f"[{e.level}] {e.module}: {e.message}" for e in error_logs
        ] + [
            f"[ALERT:{a.category}] {a.message}" for a in kill_alerts
        ],
        "models": active_models,
    }


def format_daily_report_text(data: dict[str, object]) -> str:
    """Format daily summary into a clean, readable plain-text email body."""
    lines = [
        "==============================================================",
        "DAILY TRADING SUMMARY — DEMO / PAPER ONLY (NO REAL MONEY)",
        f"Report Time: {data['report_time_colombo']} ({data['report_time_utc']})",
        "==============================================================",
        "",
        "1. PERFORMANCE & ACCOUNT",
        f"   Net PnL (after fees/slippage/funding): ${data['net_pnl_after_fees']:.2f}",
        f"   Fees / Slippage / Funding:             ${data['total_fees']:.2f} / ${data['total_slippage']:.2f} / ${data['total_funding_paid']:.2f}",
        f"   Trades (24h total / closed):           {data['trade_count_24h']} / {data['closed_trade_count_24h']}",
        f"   Win Rate:                              {float(data['win_rate']) * 100:.1f}%",
        f"   Balance / Equity:                      ${data['balance']:.2f} / ${data['equity']:.2f}",
        f"   Current / Max Drawdown:                {float(data['current_drawdown_pct']) * 100:.2f}% / {float(data['max_drawdown_pct']) * 100:.2f}%",
        f"   Coins Traded (24h):                    {', '.join(data['coins_traded']) if data['coins_traded'] else 'None (0 trades)'}",
        "",
        "2. TRADES (ENTRIES & EXITS — LAST 24H)",
    ]

    trades = data["trades"]
    if not trades:
        lines.append("   No trades executed in the last 24 hours (0 trades is valid).")
    else:
        for t in trades:
            exit_str = f"{t['exit_price']:.4f}" if t["exit_price"] is not None else "OPEN"
            pnl_str = f"${t['pnl']:.2f}" if t["pnl"] is not None else "-"
            lev_tag = (
                f"{t['selected_leverage']}x/{t['coin_exchange_max_leverage']}x max"
                if t.get("coin_exchange_max_leverage")
                else f"{t['leverage']}x"
            )
            lev_note = f" [{t['leverage_reason']}]" if t.get("leverage_reason") else ""
            lines.append(
                f"   #{t['id']} {t['symbol']} [{t['market_type']}] {t['side']} {lev_tag} "
                f"qty={t['qty']:.4f} entry={t['entry_price']:.4f} exit={exit_str} "
                f"SL={t['stop_loss']:.4f} fee=${t['fee']:.2f} pnl={pnl_str} ({t['status']}: {t['reason']}){lev_note}"
            )

    lines.append("")
    lines.append("3. OPEN POSITIONS")
    open_pos = data["open_positions"]
    if not open_pos:
        lines.append("   No open positions.")
    else:
        for p in open_pos:
            tp_str = f"{p['take_profit']:.4f}" if p["take_profit"] is not None else "-"
            lev_tag = (
                f"{p['selected_leverage']}x/{p['coin_exchange_max_leverage']}x max"
                if p.get("coin_exchange_max_leverage")
                else f"{p['leverage']}x"
            )
            lev_note = f" [{p['leverage_reason']}]" if p.get("leverage_reason") else ""
            lines.append(
                f"   #{p['id']} {p['symbol']} [{p['market_type']}] {p['side']} {lev_tag} "
                f"qty={p['qty']:.4f} entry={p['entry_price']:.4f} SL={p['stop_loss']:.4f} "
                f"TP={tp_str} stop_order_id={p['stop_order_id'] or 'NONE'}{lev_note}"
            )

    lines.append("")
    lines.append("4. PAUSE / REDUCE REASONS (LAST 24H)")
    pauses = data["pause_reasons"]
    if not pauses:
        lines.append("   None (no PAUSE/REDUCE events in last 24h).")
    else:
        for pr in pauses:
            lines.append(f"   [{pr['decision']}] {pr['symbol']} @ {pr['time_utc']}: {'; '.join(pr['reasons'])}")

    lines.append("")
    lines.append("5. ERRORS & CRITICAL ALERTS (LAST 24H)")
    errs = data["errors"]
    if not errs:
        lines.append("   None.")
    else:
        for e in errs:
            lines.append(f"   - {e}")

    lines.append("")
    lines.append("6. BOTS & ACTIVE MODEL VERSIONS")
    models = data["models"]
    if not models:
        lines.append("   No bots initialized yet.")
    else:
        for m in models:
            lines.append(
                f"   {m['symbol']} [{m['market_type']}]: running={m['running']} mode={m['execution_mode']} "
                f"kill_switch={m['kill_switch']} model={m['model_version']} approved={m['approved_for_auto']}"
            )

    return redact_text("\n".join(lines) + "\n")


def send_daily_summary_email(
    session: Session,
    now_utc: datetime | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, object]:
    """Generate and send the 20:00 Asia/Colombo daily report via Resend (even with 0 trades)."""
    settings = get_settings()
    data = build_daily_report_data(session, now_utc=now_utc)
    body_text = format_daily_report_text(data)
    date_label = str(data["report_time_colombo"])[:10]
    subject = (
        f"[DEMO TRADING BOT] Daily Summary {date_label} (20:00 LKT) | "
        f"PnL: ${data['net_pnl_after_fees']:.2f} | Trades: {data['trade_count_24h']}"
    )

    delivered = False
    delivery_error: str | None = None

    if settings.resend_api_key and settings.alert_email_to:
        owns_client = http_client is None
        client = http_client or httpx.Client(timeout=15.0)
        try:
            resp = client.post(
                RESEND_EMAILS_URL,
                headers={
                    "Authorization": f"Bearer {settings.resend_api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "from": settings.alert_email_from,
                    "to": [settings.alert_email_to.strip()],
                    "subject": subject,
                    "text": body_text,
                },
            )
            resp.raise_for_status()
            delivered = True
        except Exception as exc:
            delivery_error = redact_text(str(exc))
        finally:
            if owns_client:
                client.close()
    else:
        delivery_error = "RESEND_API_KEY or ALERT_EMAIL_TO not configured."

    alert = Alert(
        severity="INFO",
        category="daily_summary_2000_lkt",
        message=f"{subject} (delivered={delivered})",
        delivered=delivered,
        delivery_error=delivery_error,
    )
    session.add(alert)
    session.commit()
    session.refresh(alert)

    record_system_log(
        session,
        "INFO" if delivered else "WARNING",
        "daily_report",
        f"Daily summary generated for {date_label}: trades={data['trade_count_24h']}, delivered={delivered}",
    )
    return {
        "alert_id": alert.id,
        "subject": subject,
        "delivered": delivered,
        "delivery_error": delivery_error,
        "recipient": settings.alert_email_to or None,
        "summary": data,
        "body_text": body_text,
    }
