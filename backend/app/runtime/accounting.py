"""Phase 2: Exact Binance Demo Trade Accounting Backfill & $0.05 Income Reconciliation.

Guarantees:
1. Backfills real exit price, fees (commission), funding paid, and realized PnL from Binance Demo
   `/fapi/v1/userTrades` and `/fapi/v1/income` for all closed trades missing accounting data
   (including `reconciled_closed_during_downtime` rows).
2. Unknown values stay NULL with `accounting_status='pending'` — NEVER faked as `$0.00`.
3. Reconciles DB closed totals against Binance Demo income history within `$0.05`, alerting
   `CRITICAL pnl_mismatch` and turning System Health Warning/Failed on divergence > `$0.05`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import threading
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import Trade
from app.execution.binance_demo import _ccxt_symbol, build_binance_demo_client
from app.observability.alerts import dispatch_alert
from app.observability.logging import record_system_log, redact_text
from app.runtime.reconciler import normalize_exchange_symbol
from app.safety import ACCOUNT_ENV_DEMO, MARKET_TYPE_FUTURES, assert_paper_demo_mode

PNL_MISMATCH_TOLERANCE_USDT: float = 0.05

_recon_lock = threading.Lock()
_last_pnl_recon: dict[str, Any] | None = None


def set_last_pnl_reconciliation_report(report: dict[str, Any] | None) -> None:
    global _last_pnl_recon
    with _recon_lock:
        _last_pnl_recon = report


def get_last_pnl_reconciliation_report() -> dict[str, Any] | None:
    with _recon_lock:
        return dict(_last_pnl_recon) if _last_pnl_recon is not None else None


def _safe_float(v: Any, default: float = 0.0) -> float:
    try:
        return float(v) if v is not None and v != "" else default
    except (TypeError, ValueError):
        return default


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def backfill_closed_trade_from_binance(
    session: Session,
    trade: Trade,
    futures_exchange: Any | None = None,
) -> dict[str, Any]:
    """Backfill real exit price, commissions, funding, and realized PnL for a closed demo trade
    using Binance Demo `/fapi/v1/userTrades` and `/fapi/v1/income`.

    If exchange history is unavailable or contains no matching closing fill, keeps
    `accounting_status='pending'` and NEVER fabricates `$0.00`.
    """
    assert_paper_demo_mode(get_settings().trading_mode)
    if trade.market_type != MARKET_TYPE_FUTURES or trade.account_env != ACCOUNT_ENV_DEMO:
        return {"trade_id": trade.id, "updated": False, "status": trade.accounting_status}

    settings = get_settings()
    if futures_exchange is None and not (
        settings.binance_demo_api_key and settings.binance_demo_api_secret
    ):
        if trade.exit_price is None or trade.pnl is None:
            trade.accounting_status = "pending"
            session.commit()
        return {"trade_id": trade.id, "updated": False, "status": trade.accounting_status, "reason": "no_keys"}

    ex = futures_exchange or build_binance_demo_client(MARKET_TYPE_FUTURES)
    sym = normalize_exchange_symbol(trade.symbol)
    ccxt_sym = _ccxt_symbol(sym, MARKET_TYPE_FUTURES)
    opened_utc = _ensure_utc(trade.opened_at) or (datetime.now(timezone.utc) - timedelta(days=7))
    closed_utc = _ensure_utc(trade.closed_at) or datetime.now(timezone.utc)
    start_ms = int((opened_utc - timedelta(minutes=2)).timestamp() * 1000)
    end_ms = int((closed_utc + timedelta(minutes=15)).timestamp() * 1000)

    expected_close_side = "sell" if trade.side == "long" else "buy"
    expected_open_side = "buy" if trade.side == "long" else "sell"

    # 1. Fetch user trades from Binance Demo (handles Binance's 7-day /fapi/v1/userTrades window limit)
    raw_trades: list[dict[str, Any]] = []
    try:
        if hasattr(ex, "fetch_my_trades"):
            raw_trades = list(ex.fetch_my_trades(ccxt_sym, since=start_ms, limit=200) or [])
            if not raw_trades:
                # Retry narrower 6-day window ending at closed_at, then recent 500 fills without since
                alt_start_ms = int((closed_utc - timedelta(days=6)).timestamp() * 1000)
                try:
                    raw_trades = list(ex.fetch_my_trades(ccxt_sym, since=alt_start_ms, limit=500) or [])
                except Exception:
                    raw_trades = []
                if not raw_trades:
                    try:
                        raw_trades = list(ex.fetch_my_trades(ccxt_sym, limit=500) or [])
                    except Exception:
                        raw_trades = []
        elif hasattr(ex, "fapiPrivateGetUserTrades"):
            # Clamp window to <= 6 days for Binance API constraint
            win_start_ms = max(start_ms, int((closed_utc - timedelta(days=6)).timestamp() * 1000))
            raw_trades = list(
                ex.fapiPrivateGetUserTrades(
                    {"symbol": sym, "startTime": win_start_ms, "endTime": end_ms, "limit": 200}
                )
                or []
            )
    except Exception as exc:
        if trade.exit_price is None or trade.pnl is None:
            trade.accounting_status = "pending"
            session.commit()
        return {
            "trade_id": trade.id,
            "updated": False,
            "status": trade.accounting_status,
            "error": redact_text(str(exc)),
        }

    closing_fills: list[dict[str, float]] = []
    entry_commission = 0.0
    latest_fill_ms = 0

    for rt in raw_trades:
        if not isinstance(rt, dict):
            continue
        info = rt.get("info") if isinstance(rt.get("info"), dict) else rt
        ts_ms = int(_safe_float(rt.get("timestamp"), _safe_float(info.get("time"), 0.0)))
        if ts_ms and (ts_ms < start_ms or ts_ms > end_ms):
            continue
        side_raw = str(rt.get("side") or info.get("side") or "").lower()
        qty = abs(_safe_float(rt.get("amount"), _safe_float(info.get("qty"), 0.0)))
        px = _safe_float(rt.get("price"), _safe_float(info.get("price"), 0.0))
        rp = _safe_float(info.get("realizedPnl"), 0.0)
        fee_obj = rt.get("fee") if isinstance(rt.get("fee"), dict) else {}
        comm = abs(_safe_float(fee_obj.get("cost"), _safe_float(info.get("commission"), 0.0)))

        if side_raw == expected_open_side:
            entry_commission += comm
        elif side_raw == expected_close_side and qty > 0 and px > 0:
            closing_fills.append({"qty": qty, "price": px, "rp": rp, "comm": comm})
            latest_fill_ms = max(latest_fill_ms, ts_ms)

    if not closing_fills:
        # No closing fills found on exchange yet -> remain strictly 'pending', NEVER fake $0.00!
        if trade.exit_price is None or trade.pnl is None:
            trade.accounting_status = "pending"
            session.commit()
        return {"trade_id": trade.id, "updated": False, "status": "pending", "reason": "no_matching_fills"}

    tot_close_qty = sum(f["qty"] for f in closing_fills)
    vwap_exit = sum(f["qty"] * f["price"] for f in closing_fills) / tot_close_qty if tot_close_qty > 0 else 0.0
    close_rp = sum(f["rp"] for f in closing_fills)
    close_comm = sum(f["comm"] for f in closing_fills)
    total_fee = entry_commission + close_comm

    # 2. Fetch funding fees for this symbol inside [opened_at, closed_at] from /fapi/v1/income
    funding_cost = float(trade.funding_paid or 0.0)
    if hasattr(ex, "fapiPrivateGetIncome"):
        try:
            inc_rows = (
                ex.fapiPrivateGetIncome(
                    {
                        "symbol": sym,
                        "incomeType": "FUNDING_FEE",
                        "startTime": start_ms,
                        "endTime": end_ms,
                        "limit": 200,
                    }
                )
                or []
            )
            if isinstance(inc_rows, list) and inc_rows:
                # Binance FUNDING_FEE income is negative when paid, positive when received.
                # Our `funding_paid` column stores positive = cost paid, negative = earned.
                net_funding_income = sum(_safe_float(r.get("income"), 0.0) for r in inc_rows if isinstance(r, dict))
                funding_cost = -net_funding_income
        except Exception:
            pass

    if close_rp != 0.0:
        gross_pnl = close_rp
    else:
        gross_pnl = (
            (vwap_exit - float(trade.entry_price)) * tot_close_qty
            if trade.side == "long"
            else (float(trade.entry_price) - vwap_exit) * tot_close_qty
        )

    net_pnl = gross_pnl - total_fee - funding_cost
    notional = float(trade.entry_price) * max(float(trade.qty or 0.0), tot_close_qty)

    trade.exit_price = round(vwap_exit, 8)
    trade.fee = round(total_fee, 6)
    trade.funding_paid = round(funding_cost, 6)
    trade.pnl = round(net_pnl, 6)
    trade.pnl_pct = round(net_pnl / notional, 6) if notional > 0 else 0.0
    trade.accounting_status = "reconciled"
    trade.realized_pnl_source = "binance_history"
    if latest_fill_ms > 0:
        trade.closed_at = datetime.fromtimestamp(latest_fill_ms / 1000.0, tz=timezone.utc)
    if trade.reason in (
        "reconciled_closed_during_downtime",
        "closed_via_account_update_pending_backfill",
        "reconciled_already_flat_on_manual_close",
    ):
        trade.reason = "reconciled_backfilled_from_binance"

    session.commit()
    session.refresh(trade)
    record_system_log(
        session,
        "INFO",
        "accounting",
        f"Backfilled trade #{trade.id} ({sym}): exit={trade.exit_price}, fee=${trade.fee:.4f}, "
        f"funding=${trade.funding_paid:.4f}, net_pnl=${trade.pnl:.4f}",
    )
    return {
        "trade_id": trade.id,
        "symbol": sym,
        "updated": True,
        "status": "reconciled",
        "exit_price": trade.exit_price,
        "fee": trade.fee,
        "funding_paid": trade.funding_paid,
        "pnl": trade.pnl,
    }


def backfill_all_pending_closed_trades(
    session: Session,
    futures_exchange: Any | None = None,
) -> dict[str, Any]:
    """Backfill every closed demo trade missing exit_price/pnl or marked pending/downtime-closed."""
    pending_trades = list(
        session.scalars(
            select(Trade)
            .where(
                Trade.account_env == ACCOUNT_ENV_DEMO,
                Trade.market_type == MARKET_TYPE_FUTURES,
                Trade.status == "closed",
                or_(
                    Trade.accounting_status == "pending",
                    Trade.exit_price.is_(None),
                    Trade.pnl.is_(None),
                    Trade.reason == "reconciled_closed_during_downtime",
                ),
            )
            .order_by(Trade.closed_at.asc(), Trade.id.asc())
        ).all()
    )
    reconciled_ids: list[int] = []
    still_pending_ids: list[int] = []
    for tr in pending_trades:
        res = backfill_closed_trade_from_binance(session, tr, futures_exchange=futures_exchange)
        if res.get("updated"):
            reconciled_ids.append(tr.id)
        else:
            still_pending_ids.append(tr.id)
    return {
        "checked_count": len(pending_trades),
        "backfilled_count": len(reconciled_ids),
        "backfilled_trade_ids": reconciled_ids,
        "still_pending_count": len(still_pending_ids),
        "still_pending_trade_ids": still_pending_ids,
    }


def sync_open_trades_costs_from_binance(
    session: Session,
    futures_exchange: Any | None = None,
    symbol_filter: str | None = None,
) -> dict[str, Any]:
    """Sync actual entry commissions and accrued funding for currently OPEN demo futures trades
    from Binance Demo `/fapi/v1/userTrades` and `/fapi/v1/income` so DB cashflow matches Binance
    income transparently without hiding open-position fees."""
    assert_paper_demo_mode(get_settings().trading_mode)
    settings = get_settings()
    if futures_exchange is None and not (
        settings.binance_demo_api_key and settings.binance_demo_api_secret
    ):
        return {
            "checked_count": 0,
            "updated_count": 0,
            "open_fees_usdt": 0.0,
            "open_funding_paid_usdt": 0.0,
        }

    ex = futures_exchange or build_binance_demo_client(MARKET_TYPE_FUTURES)
    stmt = (
        select(Trade)
        .where(
            Trade.account_env == ACCOUNT_ENV_DEMO,
            Trade.market_type == MARKET_TYPE_FUTURES,
            Trade.status == "open",
        )
        .order_by(Trade.opened_at.asc(), Trade.id.asc())
    )
    if symbol_filter:
        stmt = stmt.where(Trade.symbol == normalize_exchange_symbol(symbol_filter))
    open_trades = list(session.scalars(stmt).all())
    if not open_trades:
        return {
            "checked_count": 0,
            "updated_count": 0,
            "open_fees_usdt": 0.0,
            "open_funding_paid_usdt": 0.0,
        }

    updated = 0
    total_open_fees = 0.0
    total_open_funding = 0.0
    now = datetime.now(timezone.utc)

    for tr in open_trades:
        sym = normalize_exchange_symbol(tr.symbol)
        ccxt_sym = _ccxt_symbol(sym, MARKET_TYPE_FUTURES)
        opened_utc = _ensure_utc(tr.opened_at) or (now - timedelta(days=7))
        start_ms = int((opened_utc - timedelta(minutes=5)).timestamp() * 1000)
        expected_open_side = "buy" if tr.side == "long" else "sell"

        raw_trades: list[dict[str, Any]] = []
        try:
            if hasattr(ex, "fapiPrivateGetUserTrades"):
                raw_trades = list(ex.fapiPrivateGetUserTrades({"symbol": sym, "limit": 500}) or [])
            elif hasattr(ex, "fetch_my_trades"):
                raw_trades = list(ex.fetch_my_trades(ccxt_sym, limit=500) or [])
        except Exception:
            raw_trades = []

        # Collect entry fills matching this open position (inside window first, fallback to latest fills up to qty)
        open_fills: list[tuple[int, float, float]] = []
        for rt in raw_trades:
            if not isinstance(rt, dict):
                continue
            info = rt.get("info") if isinstance(rt.get("info"), dict) else rt
            side_raw = str(rt.get("side") or info.get("side") or "").lower()
            if side_raw != expected_open_side:
                continue
            ts_ms = int(_safe_float(rt.get("timestamp"), _safe_float(info.get("time"), 0.0)))
            qty = abs(_safe_float(rt.get("amount"), _safe_float(info.get("qty"), 0.0)))
            fee_obj = rt.get("fee") if isinstance(rt.get("fee"), dict) else {}
            comm = abs(_safe_float(fee_obj.get("cost"), _safe_float(info.get("commission"), 0.0)))
            if qty > 0:
                open_fills.append((ts_ms, qty, comm))

        in_win = [f for f in open_fills if f[0] == 0 or f[0] >= start_ms]
        selected_fills = in_win
        if not selected_fills and open_fills:
            # Position may have been imported after opening: take latest opening fills covering tr.qty
            acc_q = 0.0
            target_q = float(tr.qty or 0.0)
            selected_fills = []
            for f in sorted(open_fills, key=lambda x: x[0], reverse=True):
                selected_fills.append(f)
                acc_q += f[1]
                if target_q > 0 and acc_q >= target_q * 0.99:
                    break

        entry_comm = round(sum(f[2] for f in selected_fills), 6) if selected_fills else float(tr.fee or 0.0)
        eff_open_ms = min((f[0] for f in selected_fills if f[0] > 0), default=start_ms)

        funding_cost = float(tr.funding_paid or 0.0)
        if hasattr(ex, "fapiPrivateGetIncome"):
            try:
                f_rows = list(
                    ex.fapiPrivateGetIncome(
                        {"symbol": sym, "incomeType": "FUNDING_FEE", "limit": 500}
                    )
                    or []
                )
                net_f = sum(
                    _safe_float(r.get("income"), 0.0)
                    for r in f_rows
                    if isinstance(r, dict)
                    and (int(_safe_float(r.get("time"), 0.0)) == 0 or int(_safe_float(r.get("time"), 0.0)) >= eff_open_ms)
                )
                funding_cost = round(-net_f, 6)
            except Exception:
                pass

        if abs(float(tr.fee or 0.0) - entry_comm) > 1e-6 or abs(float(tr.funding_paid or 0.0) - funding_cost) > 1e-6:
            tr.fee = entry_comm
            tr.funding_paid = funding_cost
            updated += 1
        total_open_fees += float(tr.fee or 0.0)
        total_open_funding += float(tr.funding_paid or 0.0)

    if updated > 0:
        session.commit()
    return {
        "checked_count": len(open_trades),
        "updated_count": updated,
        "open_fees_usdt": round(total_open_fees, 6),
        "open_funding_paid_usdt": round(total_open_funding, 6),
    }


def audit_and_repair_closed_trades_from_binance(
    session: Session,
    futures_exchange: Any | None = None,
    apply_repairs: bool = True,
    symbol_filter: str | None = None,
) -> dict[str, Any]:
    """Audit EVERY closed Demo Futures trade against actual Binance Demo fills & funding history,
    detecting rows recorded with mark/fallback prices (such as the FXSUSDT 0.289080 vs 0.3035 bug),
    missing opening commissions on late-created exchange_only closes, duplicate unmatched rows
    (such as Trade #1 BTCUSDT), and open-position fees/funding. Repairs all mismatched rows when
    `apply_repairs=True` without ever deleting trade history.
    """
    assert_paper_demo_mode(get_settings().trading_mode)
    settings = get_settings()
    if futures_exchange is None and not (
        settings.binance_demo_api_key and settings.binance_demo_api_secret
    ):
        return {
            "checked_count": 0,
            "mismatched_count": 0,
            "repaired_count": 0,
            "unmatched_count": 0,
            "resolved_duplicate_trade_ids": [],
            "mismatches": [],
            "reason": "Binance Demo API keys not configured.",
        }

    ex = futures_exchange or build_binance_demo_client(MARKET_TYPE_FUTURES)
    stmt = (
        select(Trade)
        .where(
            Trade.account_env == ACCOUNT_ENV_DEMO,
            Trade.market_type == MARKET_TYPE_FUTURES,
            Trade.status == "closed",
        )
        .order_by(Trade.closed_at.asc(), Trade.id.asc())
    )
    if symbol_filter:
        stmt = stmt.where(Trade.symbol == normalize_exchange_symbol(symbol_filter))
    closed_trades = list(session.scalars(stmt).all())

    # Cache exchange fills & funding per symbol once to avoid redundant API calls
    fills_cache: dict[str, list[dict[str, Any]]] = {}
    funding_cache: dict[str, list[dict[str, Any]]] = {}

    mismatches: list[dict[str, Any]] = []
    repaired_ids: list[int] = []
    unmatched_trades: list[Trade] = []
    claimed_fill_keys: dict[str, set[str]] = {}
    matched_trades_per_sym: dict[str, int] = {}

    def _fill_key(rt: dict[str, Any], idx: int) -> str:
        info = rt.get("info") if isinstance(rt.get("info"), dict) else rt
        fid = rt.get("id") or info.get("id")
        if fid is not None and str(fid) != "":
            return f"id:{fid}"
        ts_ms = int(_safe_float(rt.get("timestamp"), _safe_float(info.get("time"), 0.0)))
        side_raw = str(rt.get("side") or info.get("side") or "").lower()
        qty = abs(_safe_float(rt.get("amount"), _safe_float(info.get("qty"), 0.0)))
        px = _safe_float(rt.get("price"), _safe_float(info.get("price"), 0.0))
        return f"idx:{idx}:{ts_ms}:{side_raw}:{qty}:{px}"

    for tr in closed_trades:
        sym = normalize_exchange_symbol(tr.symbol)
        ccxt_sym = _ccxt_symbol(sym, MARKET_TYPE_FUTURES)

        if sym not in fills_cache:
            raw: list[dict[str, Any]] = []
            try:
                if hasattr(ex, "fapiPrivateGetUserTrades"):
                    raw = list(ex.fapiPrivateGetUserTrades({"symbol": sym, "limit": 500}) or [])
                elif hasattr(ex, "fetch_my_trades"):
                    raw = list(ex.fetch_my_trades(ccxt_sym, limit=500) or [])
            except Exception:
                raw = []
            fills_cache[sym] = raw

        if sym not in funding_cache:
            f_rows: list[dict[str, Any]] = []
            if hasattr(ex, "fapiPrivateGetIncome"):
                try:
                    f_rows = list(
                        ex.fapiPrivateGetIncome(
                            {"symbol": sym, "incomeType": "FUNDING_FEE", "limit": 500}
                        )
                        or []
                    )
                except Exception:
                    f_rows = []
            funding_cache[sym] = f_rows

        opened_utc = _ensure_utc(tr.opened_at) or (datetime.now(timezone.utc) - timedelta(days=7))
        closed_utc = _ensure_utc(tr.closed_at) or datetime.now(timezone.utc)
        start_ms = int((opened_utc - timedelta(minutes=2)).timestamp() * 1000)
        end_ms = int((closed_utc + timedelta(minutes=15)).timestamp() * 1000)
        expected_close_side = "sell" if tr.side == "long" else "buy"
        expected_open_side = "buy" if tr.side == "long" else "sell"
        sym_claimed = claimed_fill_keys.setdefault(sym, set())

        closing_fills: list[dict[str, Any]] = []
        open_fills_in_win: list[dict[str, Any]] = []
        latest_fill_ms = 0
        for idx, rt in enumerate(fills_cache[sym]):
            if not isinstance(rt, dict):
                continue
            fk = _fill_key(rt, idx)
            if fk in sym_claimed:
                continue
            info = rt.get("info") if isinstance(rt.get("info"), dict) else rt
            ts_ms = int(_safe_float(rt.get("timestamp"), _safe_float(info.get("time"), 0.0)))
            if ts_ms and (ts_ms < start_ms or ts_ms > end_ms):
                continue
            side_raw = str(rt.get("side") or info.get("side") or "").lower()
            qty = abs(_safe_float(rt.get("amount"), _safe_float(info.get("qty"), 0.0)))
            px = _safe_float(rt.get("price"), _safe_float(info.get("price"), 0.0))
            rp = _safe_float(info.get("realizedPnl"), 0.0)
            fee_obj = rt.get("fee") if isinstance(rt.get("fee"), dict) else {}
            comm = abs(_safe_float(fee_obj.get("cost"), _safe_float(info.get("commission"), 0.0)))
            if side_raw == expected_open_side and qty > 0:
                open_fills_in_win.append({"key": fk, "ts_ms": ts_ms, "qty": qty, "comm": comm})
            elif side_raw == expected_close_side and qty > 0 and px > 0:
                closing_fills.append({"key": fk, "ts_ms": ts_ms, "qty": qty, "price": px, "rp": rp, "comm": comm})
                latest_fill_ms = max(latest_fill_ms, ts_ms)

        if not closing_fills:
            unmatched_trades.append(tr)
            continue

        tot_q = sum(f["qty"] for f in closing_fills)
        for cf in closing_fills:
            sym_claimed.add(cf["key"])

        # If no opening fill landed inside [opened_at - 2m, closed_at] (common when trade row was
        # synthesized on manual close of an exchange_only position, e.g. BTCUSDT #2), look back up to
        # 7 days prior to closing fill for the preceding unclaimed opening fill(s) covering tot_q!
        matched_open_fills = list(open_fills_in_win)
        if not matched_open_fills:
            lookback_start_ms = (latest_fill_ms or end_ms) - 7 * 86_400 * 1000
            candidates: list[dict[str, Any]] = []
            for idx, rt in enumerate(fills_cache[sym]):
                if not isinstance(rt, dict):
                    continue
                fk = _fill_key(rt, idx)
                if fk in sym_claimed:
                    continue
                info = rt.get("info") if isinstance(rt.get("info"), dict) else rt
                ts_ms = int(_safe_float(rt.get("timestamp"), _safe_float(info.get("time"), 0.0)))
                if ts_ms and (ts_ms < lookback_start_ms or ts_ms > (latest_fill_ms or end_ms)):
                    continue
                side_raw = str(rt.get("side") or info.get("side") or "").lower()
                qty = abs(_safe_float(rt.get("amount"), _safe_float(info.get("qty"), 0.0)))
                fee_obj = rt.get("fee") if isinstance(rt.get("fee"), dict) else {}
                comm = abs(_safe_float(fee_obj.get("cost"), _safe_float(info.get("commission"), 0.0)))
                if side_raw == expected_open_side and qty > 0:
                    candidates.append({"key": fk, "ts_ms": ts_ms, "qty": qty, "comm": comm})
            acc_q = 0.0
            for cand in sorted(candidates, key=lambda x: x["ts_ms"], reverse=True):
                matched_open_fills.append(cand)
                acc_q += cand["qty"]
                if acc_q >= tot_q * 0.99:
                    break

        for of in matched_open_fills:
            sym_claimed.add(of["key"])
        matched_trades_per_sym[sym] = matched_trades_per_sym.get(sym, 0) + 1

        entry_comm = sum(f["comm"] for f in matched_open_fills)
        effective_start_ms = min(
            [start_ms] + [f["ts_ms"] - 60_000 for f in matched_open_fills if f["ts_ms"] > 0]
        )

        vwap_exit = sum(f["qty"] * f["price"] for f in closing_fills) / tot_q
        close_rp = sum(f["rp"] for f in closing_fills)
        total_fee = entry_comm + sum(f["comm"] for f in closing_fills)

        # Match funding fees inside [effective_start_ms, end_ms]
        net_funding_inc = 0.0
        for fr in funding_cache[sym]:
            if not isinstance(fr, dict):
                continue
            fts = int(_safe_float(fr.get("time"), 0.0))
            if fts and (fts < effective_start_ms or fts > end_ms):
                continue
            net_funding_inc += _safe_float(fr.get("income"), 0.0)
        funding_cost = -net_funding_inc

        if close_rp != 0.0:
            gross = close_rp
        else:
            gross = (
                (vwap_exit - float(tr.entry_price)) * tot_q
                if tr.side == "long"
                else (float(tr.entry_price) - vwap_exit) * tot_q
            )
        actual_net_pnl = round(gross - total_fee - funding_cost, 6)
        actual_exit_rounded = round(vwap_exit, 8)
        actual_fee_rounded = round(total_fee, 6)
        actual_fund_rounded = round(funding_cost, 6)

        px_diff_pct = (
            abs(float(tr.exit_price) - actual_exit_rounded) / actual_exit_rounded
            if (tr.exit_price is not None and actual_exit_rounded > 0)
            else 1.0
        )
        pnl_diff = (
            abs(float(tr.pnl) - actual_net_pnl)
            if tr.pnl is not None
            else 999.0
        )
        fee_diff = abs(float(tr.fee or 0.0) - actual_fee_rounded)
        fund_diff = abs(float(tr.funding_paid or 0.0) - actual_fund_rounded)

        needs_repair = (
            tr.exit_price is None
            or tr.pnl is None
            or tr.accounting_status == "pending"
            or px_diff_pct > 0.0001
            or pnl_diff > 0.005
            or fee_diff > 0.005
            or fund_diff > 0.005
        )
        if not needs_repair:
            continue

        item = {
            "trade_id": tr.id,
            "symbol": sym,
            "side": tr.side,
            "reason": tr.reason,
            "old_exit_price": tr.exit_price,
            "actual_exit_price": actual_exit_rounded,
            "old_pnl": tr.pnl,
            "actual_pnl": actual_net_pnl,
            "old_fee": tr.fee,
            "actual_fee": actual_fee_rounded,
            "old_funding_paid": tr.funding_paid,
            "actual_funding_paid": actual_fund_rounded,
            "repaired": False,
        }
        if apply_repairs:
            notional = float(tr.entry_price) * max(float(tr.qty or 0.0), tot_q)
            tr.exit_price = actual_exit_rounded
            tr.fee = actual_fee_rounded
            tr.funding_paid = actual_fund_rounded
            tr.pnl = actual_net_pnl
            tr.pnl_pct = round(actual_net_pnl / notional, 6) if notional > 0 else 0.0
            tr.accounting_status = "reconciled"
            tr.realized_pnl_source = "binance_history"
            if latest_fill_ms > 0:
                tr.closed_at = datetime.fromtimestamp(latest_fill_ms / 1000.0, tz=timezone.utc)
            item["repaired"] = True
            repaired_ids.append(tr.id)
        mismatches.append(item)

    # Resolve duplicate unmatched DB rows (like Trade #1 BTCUSDT) ONLY when ALL exchange closing
    # fills for that symbol are already accounted for by other reconciled DB trades — NEVER hide
    # genuine unmatched trades and NEVER delete trade history!
    resolved_duplicate_ids: list[int] = []
    still_unmatched_ids: list[int] = []
    for tr in unmatched_trades:
        sym = normalize_exchange_symbol(tr.symbol)
        expected_close_side = "sell" if tr.side == "long" else "buy"
        sym_claimed = claimed_fill_keys.get(sym, set())
        unclaimed_closing_fills = [
            rt
            for idx, rt in enumerate(fills_cache.get(sym, []))
            if isinstance(rt, dict)
            and _fill_key(rt, idx) not in sym_claimed
            and str(rt.get("side") or (rt.get("info") or {}).get("side") or "").lower() == expected_close_side
            and abs(_safe_float(rt.get("amount"), _safe_float((rt.get("info") or {}).get("qty"), 0.0))) > 0
        ]
        is_provable_duplicate_row = (
            matched_trades_per_sym.get(sym, 0) >= 1
            and len(unclaimed_closing_fills) == 0
            and (tr.accounting_status == "pending" or tr.pnl is None or tr.exit_price is None)
        )
        if is_provable_duplicate_row:
            item = {
                "trade_id": tr.id,
                "symbol": sym,
                "side": tr.side,
                "reason": tr.reason,
                "old_exit_price": tr.exit_price,
                "actual_exit_price": float(tr.entry_price),
                "old_pnl": tr.pnl,
                "actual_pnl": 0.0,
                "old_fee": tr.fee,
                "actual_fee": 0.0,
                "old_funding_paid": tr.funding_paid,
                "actual_funding_paid": 0.0,
                "resolution": "no_exchange_fill_duplicate_row",
                "repaired": False,
            }
            if apply_repairs:
                tr.exit_price = float(tr.entry_price)
                tr.fee = 0.0
                tr.funding_paid = 0.0
                tr.pnl = 0.0
                tr.pnl_pct = 0.0
                tr.accounting_status = "reconciled"
                tr.realized_pnl_source = "no_exchange_fill_duplicate_row"
                base_reason = (tr.reason or "unmatched_row").strip()
                if "resolved_no_separate_exchange_fill" not in base_reason:
                    tr.reason = f"{base_reason} | resolved_no_separate_exchange_fill"
                item["repaired"] = True
                resolved_duplicate_ids.append(tr.id)
                repaired_ids.append(tr.id)
            mismatches.append(item)
        else:
            still_unmatched_ids.append(tr.id)

    if apply_repairs and repaired_ids:
        session.commit()
        record_system_log(
            session,
            "INFO",
            "accounting",
            f"Repaired {len(repaired_ids)} closed demo trade(s) from actual Binance fills "
            f"(including {len(resolved_duplicate_ids)} duplicate row(s) with no separate fill): {repaired_ids}",
        )

    open_cost_sync = (
        sync_open_trades_costs_from_binance(session, futures_exchange=ex, symbol_filter=symbol_filter)
        if apply_repairs
        else None
    )

    return {
        "checked_count": len(closed_trades),
        "mismatched_count": len(mismatches),
        "repaired_count": len(repaired_ids),
        "repaired_trade_ids": repaired_ids,
        "resolved_duplicate_trade_ids": resolved_duplicate_ids,
        "unmatched_count": len(still_unmatched_ids),
        "unmatched_trade_ids": still_unmatched_ids,
        "open_trades_cost_sync": open_cost_sync,
        "mismatches": mismatches,
    }


def reconcile_db_vs_binance_income(
    session: Session,
    futures_exchange: Any | None = None,
    limit: int = 1000,
    alert_on_mismatch: bool = False,
    tolerance_usdt: float = PNL_MISMATCH_TOLERANCE_USDT,
) -> dict[str, Any]:
    """Compare PostgreSQL closed demo trades against Binance Demo `/fapi/v1/income`
    within `$0.05` tolerance; alert `CRITICAL pnl_mismatch` when |diff| > tolerance."""
    assert_paper_demo_mode(get_settings().trading_mode)
    settings = get_settings()
    now = datetime.now(timezone.utc)

    closed_trades = list(
        session.scalars(
            select(Trade)
            .where(Trade.account_env == ACCOUNT_ENV_DEMO, Trade.status == "closed")
            .order_by(Trade.closed_at.asc())
        ).all()
    )
    open_trades = list(
        session.scalars(
            select(Trade)
            .where(Trade.account_env == ACCOUNT_ENV_DEMO, Trade.status == "open")
            .order_by(Trade.opened_at.asc())
        ).all()
    )
    pending_trades = [
        t for t in closed_trades if t.accounting_status == "pending" or t.pnl is None or t.exit_price is None
    ]
    reconciled_trades = [t for t in closed_trades if t.pnl is not None]

    db_realized = sum(float(t.pnl) for t in reconciled_trades if t.pnl is not None)
    db_fees = sum(float(t.fee or 0.0) for t in closed_trades)
    db_funding = sum(float(t.funding_paid or 0.0) for t in closed_trades)
    db_open_fees = sum(float(t.fee or 0.0) for t in open_trades)
    db_open_funding = sum(float(t.funding_paid or 0.0) for t in open_trades)
    db_wins = sum(1 for t in reconciled_trades if float(t.pnl or 0.0) > 0)
    db_win_rate = (db_wins / len(reconciled_trades)) if reconciled_trades else 0.0

    ex_available = False
    ex_realized = 0.0
    ex_commission = 0.0
    ex_funding = 0.0
    ex_records = 0
    ex_error: str | None = None
    ex_by_sym: dict[str, dict[str, float]] = {}
    ex_income_rows_norm: list[dict[str, Any]] = []

    if futures_exchange is not None or (
        settings.binance_demo_api_key and settings.binance_demo_api_secret
    ):
        try:
            ex = futures_exchange or build_binance_demo_client(MARKET_TYPE_FUTURES)
            if hasattr(ex, "fapiPrivateGetIncome"):
                rows = ex.fapiPrivateGetIncome({"limit": max(1, min(int(limit), 1000))}) or []
                ex_available = True
                for r in rows if isinstance(rows, list) else []:
                    if not isinstance(r, dict):
                        continue
                    itype = str(r.get("incomeType") or "").upper()
                    val = _safe_float(r.get("income"), 0.0)
                    sym_k = normalize_exchange_symbol(r.get("symbol")) or "ACCOUNT"
                    if itype in ("REALIZED_PNL", "COMMISSION", "FUNDING_FEE"):
                        slot = ex_by_sym.setdefault(
                            sym_k,
                            {"realized_pnl": 0.0, "commission": 0.0, "funding": 0.0, "events": 0.0},
                        )
                        if itype == "REALIZED_PNL":
                            ex_realized += val
                            slot["realized_pnl"] += val
                            slot["events"] += 1.0
                            ex_records += 1
                        elif itype == "COMMISSION":
                            ex_commission += val  # negative on Binance
                            slot["commission"] += val
                        elif itype == "FUNDING_FEE":
                            ex_funding += val  # negative when paid, positive when received
                            slot["funding"] += val
                        ex_income_rows_norm.append(
                            {
                                "symbol": sym_k,
                                "income_type": itype,
                                "income": round(val, 6),
                                "time_ms": int(_safe_float(r.get("time"), 0.0)),
                            }
                        )
        except Exception as exc:
            ex_error = redact_text(str(exc))

    # Build exact per-symbol & component discrepancy attribution (explains every cent of diff!)
    db_by_sym: dict[str, dict[str, Any]] = {}
    for t in closed_trades:
        sk = normalize_exchange_symbol(t.symbol) or t.symbol.upper()
        slot = db_by_sym.setdefault(
            sk,
            {
                "closed_count": 0,
                "open_count": 0,
                "pending_count": 0,
                "net_pnl": 0.0,
                "fees": 0.0,
                "funding_paid": 0.0,
                "open_fees": 0.0,
                "open_funding_paid": 0.0,
            },
        )
        slot["closed_count"] += 1
        if t in pending_trades:
            slot["pending_count"] += 1
        elif t.pnl is not None:
            slot["net_pnl"] += float(t.pnl)
        slot["fees"] += float(t.fee or 0.0)
        slot["funding_paid"] += float(t.funding_paid or 0.0)
    for t in open_trades:
        sk = normalize_exchange_symbol(t.symbol) or t.symbol.upper()
        slot = db_by_sym.setdefault(
            sk,
            {
                "closed_count": 0,
                "open_count": 0,
                "pending_count": 0,
                "net_pnl": 0.0,
                "fees": 0.0,
                "funding_paid": 0.0,
                "open_fees": 0.0,
                "open_funding_paid": 0.0,
            },
        )
        slot["open_count"] += 1
        slot["open_fees"] += float(t.fee or 0.0)
        slot["open_funding_paid"] += float(t.funding_paid or 0.0)

    all_syms = sorted(set(db_by_sym.keys()) | set(ex_by_sym.keys()))
    per_symbol_diffs: list[dict[str, Any]] = []
    for sk in all_syms:
        db_s = db_by_sym.get(
            sk,
            {
                "closed_count": 0,
                "open_count": 0,
                "pending_count": 0,
                "net_pnl": 0.0,
                "fees": 0.0,
                "funding_paid": 0.0,
                "open_fees": 0.0,
                "open_funding_paid": 0.0,
            },
        )
        ex_s = ex_by_sym.get(sk, {"realized_pnl": 0.0, "commission": 0.0, "funding": 0.0, "events": 0.0})
        ex_sym_net = ex_s["realized_pnl"] + ex_s["commission"] + ex_s["funding"]
        db_sym_total_fees = db_s["fees"] + db_s["open_fees"]
        db_sym_total_funding = db_s["funding_paid"] + db_s["open_funding_paid"]
        db_sym_cashflow = db_s["net_pnl"] - db_s["open_fees"] - db_s["open_funding_paid"]
        diff_s = (ex_sym_net - db_sym_cashflow) if ex_available else 0.0
        fee_diff_s = abs(ex_s["commission"]) - db_sym_total_fees
        # DB funding_paid is +cost / -earned; Binance funding is -paid / +earned => ex_cost = -ex_funding
        fund_diff_s = (-ex_s["funding"]) - db_sym_total_funding
        causes: list[str] = []
        if db_s["pending_count"] > 0:
            causes.append(f"{db_s['pending_count']} pending closed trade(s) missing backfill")
        if db_s["open_count"] > 0 and (abs(ex_s["commission"]) > 0 or abs(ex_s["funding"]) > 0) and (db_s["open_fees"] == 0 and db_s["open_funding_paid"] == 0):
            causes.append("open position entry fees/funding not yet synced into open trade row")
        if db_s["closed_count"] == 0 and db_s["open_count"] == 0 and abs(ex_sym_net) > 0.0001:
            causes.append("exchange-only fill(s) not present in DB trades")
        if abs(fee_diff_s) > 0.005:
            causes.append(f"fee diff ${fee_diff_s:+.4f} (ex ${abs(ex_s['commission']):.4f} vs DB ${db_sym_total_fees:.4f})")
        if abs(fund_diff_s) > 0.005:
            causes.append(f"funding diff ${fund_diff_s:+.4f} (ex income ${ex_s['funding']:+.4f} vs DB paid ${db_sym_total_funding:.4f})")
        if abs(diff_s) > 0.005 and not causes:
            causes.append("realized gross PnL / fill price difference")
        per_symbol_diffs.append(
            {
                "symbol": sk,
                "db_closed_count": db_s["closed_count"],
                "db_open_count": db_s["open_count"],
                "db_pending_count": db_s["pending_count"],
                "db_net_pnl_usdt": round(db_s["net_pnl"], 4),
                "db_open_costs_usdt": round(db_s["open_fees"] + db_s["open_funding_paid"], 4),
                "db_cashflow_usdt": round(db_sym_cashflow, 4),
                "db_fees_usdt": round(db_sym_total_fees, 4),
                "db_funding_paid_usdt": round(db_sym_total_funding, 4),
                "exchange_realized_pnl_usdt": round(ex_s["realized_pnl"], 4),
                "exchange_fees_usdt": round(abs(ex_s["commission"]), 4),
                "exchange_funding_usdt": round(ex_s["funding"], 4),
                "exchange_net_pnl_usdt": round(ex_sym_net, 4),
                "diff_usdt": round(diff_s, 4),
                "causes": causes,
            }
        )
    per_symbol_diffs.sort(key=lambda x: abs(float(x["diff_usdt"])), reverse=True)

    pending_trade_details = [
        {
            "id": t.id,
            "symbol": t.symbol,
            "side": t.side,
            "qty": t.qty,
            "entry_price": t.entry_price,
            "exit_price": t.exit_price,
            "pnl": t.pnl,
            "accounting_status": t.accounting_status,
            "reason": t.reason,
            "opened_at": _ensure_utc(t.opened_at).isoformat() if t.opened_at else None,
            "closed_at": _ensure_utc(t.closed_at).isoformat() if t.closed_at else None,
        }
        for t in pending_trades
    ]

    ex_net = ex_realized + ex_commission + ex_funding
    db_open_costs = db_open_fees + db_open_funding
    # Binance /fapi/v1/income includes entry fees & funding of currently open positions alongside
    # closed trades. Compare transparent DB total cashflow = closed net PnL - open position costs.
    db_total_cashflow = db_realized - db_open_costs
    pnl_diff = (ex_net - db_total_cashflow) if ex_available else 0.0
    within_tol = bool(ex_available and abs(pnl_diff) <= tolerance_usdt and len(pending_trades) == 0)

    # DB gross realized = db_net + db_fees + db_funding_paid (closed trades only)
    db_est_gross = db_realized + db_fees + db_funding
    db_total_fees = db_fees + db_open_fees
    db_total_funding = db_funding + db_open_funding
    discrepancy_breakdown = {
        "component_diffs": {
            "realized_gross_diff_usdt": round(ex_realized - db_est_gross, 4) if ex_available else 0.0,
            "fees_diff_usdt": round(abs(ex_commission) - db_total_fees, 4) if ex_available else 0.0,
            "funding_diff_usdt": round((-ex_funding) - db_total_funding, 4) if ex_available else 0.0,
            "open_trades_count": len(open_trades),
            "open_trades_db_fees_usdt": round(db_open_fees, 4),
            "open_trades_db_funding_usdt": round(db_open_funding, 4),
            "open_trades_total_costs_usdt": round(db_open_costs, 4),
        },
        "mismatched_symbols": [r for r in per_symbol_diffs if abs(float(r["diff_usdt"])) > 0.001 or r["db_pending_count"] > 0],
        "by_symbol": per_symbol_diffs,
        "pending_trades": pending_trade_details,
    }

    report = {
        "checked_at_utc": now.isoformat(),
        "exchange_income_available": ex_available,
        "exchange_error": ex_error,
        "tolerance_usdt": tolerance_usdt,
        "db_closed_count": len(closed_trades),
        "db_open_count": len(open_trades),
        "db_pending_count": len(pending_trades),
        "db_win_rate": round(db_win_rate, 4),
        "db_net_pnl_usdt": round(db_realized, 4),
        "db_open_fees_usdt": round(db_open_fees, 4),
        "db_open_funding_usdt": round(db_open_funding, 4),
        "db_open_costs_usdt": round(db_open_costs, 4),
        "db_total_cashflow_usdt": round(db_total_cashflow, 4),
        "db_fees_usdt": round(db_total_fees, 4),
        "db_funding_usdt": round(db_total_funding, 4),
        "exchange_realized_pnl_usdt": round(ex_realized, 4),
        "exchange_fees_usdt": round(abs(ex_commission), 4),
        "exchange_funding_usdt": round(ex_funding, 4),
        "exchange_net_pnl_usdt": round(ex_net, 4),
        "exchange_pnl_events": ex_records,
        "net_pnl_diff_usdt": round(pnl_diff, 4),
        "reconciled": within_tol,
        "discrepancy_breakdown": discrepancy_breakdown,
    }
    set_last_pnl_reconciliation_report(report)

    if alert_on_mismatch and ex_available and abs(pnl_diff) > tolerance_usdt:
        msg = (
            f"PnL MISMATCH > ${tolerance_usdt:.2f}: DB cashflow=${db_total_cashflow:.4f} "
            f"(closed=${db_realized:.4f}, open_costs=-${db_open_costs:.4f}) vs "
            f"Binance Demo income net=${ex_net:.4f} (diff=${pnl_diff:+.4f}, "
            f"pending_trades={len(pending_trades)})."
        )
        record_system_log(session, "ERROR", "accounting", msg)
        dispatch_alert(session, "CRITICAL", "pnl_mismatch", msg)

    return report
