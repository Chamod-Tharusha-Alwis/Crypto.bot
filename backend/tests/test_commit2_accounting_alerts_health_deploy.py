"""Commit 2 tests:
1. Trade #1 duplicate BTCUSDT resolution + Trade #2 opening commission lookback + open-position
   entry fees/funding sync -> reconciliation mismatch drops < $0.05 without deleting history
   or hiding genuine unmatched trades.
2. Health Check #13 verifies BOTH SL and TP on every open futures position.
3. Repeating pnl_mismatch alerts upsert ONE active DB Alert row instead of duplicating every minute.
4. Clean deploy (exec uvicorn + stop_grace_period) & INFO stdout logging configured.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Alert, Trade
from app.observability.alerts import dispatch_alert
from app.observability.logging import logger as trading_bot_logger
from app.runtime.accounting import (
    PNL_MISMATCH_TOLERANCE_USDT,
    audit_and_repair_closed_trades_from_binance,
    reconcile_db_vs_binance_income,
)
from app.runtime.preflight import run_system_preflight
from app.safety import ACCOUNT_ENV_DEMO, MARKET_TYPE_FUTURES


class _FakeReconcileExchange:
    def __init__(self, fills_by_sym: dict[str, list[dict]], income_rows: list[dict]) -> None:
        self._fills = fills_by_sym
        self._income = income_rows

    def fapiPrivateGetUserTrades(self, params: dict) -> list[dict]:
        sym = str(params.get("symbol", "")).upper()
        return list(self._fills.get(sym, []))

    def fapiPrivateGetIncome(self, params: dict) -> list[dict]:
        sym = params.get("symbol")
        itype = params.get("incomeType")
        out = []
        for r in self._income:
            if sym and str(r.get("symbol", "")).upper() != str(sym).upper():
                continue
            if itype and str(r.get("incomeType", "")).upper() != str(itype).upper():
                continue
            out.append(r)
        return out


def test_trade1_duplicate_resolution_late_open_commission_and_open_position_fees(migrated_db) -> None:
    """Reproduce exact EC2 live case:
    - Binance Demo BTCUSDT has ONE round-trip (13:45 BUY comm=0.058395, 16:00 funding=-0.014665,
      19:26 SELL rp=-1.296900, comm=0.057876 -> net=-1.427836).
    - DB has Trade #1 (pending duplicate) + Trade #2 (manual close opened late at 19:25 -> missed
      13:45 opening comm & 16:00 funding).
    - Open trades TURBOUSDT & ACUUSDT have entry comm & funding already in Binance /fapi/v1/income.
    After repair + open cost sync: mismatch < $0.05, 0 pending, Trade #1 preserved (not deleted),
    AND a genuine unmatched trade on ETHUSDT (no other reconciled trade) is NEVER hidden."""
    t_open = datetime(2026, 12, 30, 13, 45, 35, tzinfo=timezone.utc)
    t_fund = datetime(2026, 12, 30, 16, 0, 0, tzinfo=timezone.utc)
    t_close = datetime(2026, 12, 30, 19, 26, 22, tzinfo=timezone.utc)
    t_turbo = datetime(2027, 1, 2, 1, 0, 0, tzinfo=timezone.utc)

    fills_by_sym = {
        "BTCUSDT": [
            {
                "id": 575916269,
                "symbol": "BTCUSDT",
                "side": "BUY",
                "qty": "0.003",
                "price": "48662.10",
                "realizedPnl": "0",
                "commission": "0.05839452",
                "time": int(t_open.timestamp() * 1000),
            },
            {
                "id": 576011281,
                "symbol": "BTCUSDT",
                "side": "SELL",
                "qty": "0.003",
                "price": "48229.80",
                "realizedPnl": "-1.296900",
                "commission": "0.05787576",
                "time": int(t_close.timestamp() * 1000),
            },
        ],
        "TURBOUSDT": [
            {
                "id": 9001,
                "symbol": "TURBOUSDT",
                "side": "BUY",
                "qty": "40463",
                "price": "0.0005176",
                "realizedPnl": "0",
                "commission": "0.010472",
                "time": int(t_turbo.timestamp() * 1000),
            }
        ],
    }
    income_rows = [
        {"symbol": "BTCUSDT", "incomeType": "COMMISSION", "income": "-0.05839452", "time": int(t_open.timestamp() * 1000)},
        {"symbol": "BTCUSDT", "incomeType": "FUNDING_FEE", "income": "-0.01466519", "time": int(t_fund.timestamp() * 1000)},
        {"symbol": "BTCUSDT", "incomeType": "REALIZED_PNL", "income": "-1.29690000", "time": int(t_close.timestamp() * 1000)},
        {"symbol": "BTCUSDT", "incomeType": "COMMISSION", "income": "-0.05787576", "time": int(t_close.timestamp() * 1000)},
        {"symbol": "TURBOUSDT", "incomeType": "COMMISSION", "income": "-0.01047200", "time": int(t_turbo.timestamp() * 1000)},
        {"symbol": "TURBOUSDT", "incomeType": "FUNDING_FEE", "income": "-0.01430000", "time": int((t_turbo + timedelta(hours=2)).timestamp() * 1000)},
    ]
    ex = _FakeReconcileExchange(fills_by_sym, income_rows)

    with Session(migrated_db) as sess:
        # Trade #1: duplicate pending BTCUSDT row from earlier fail-close mismatch
        tr1 = Trade(
            account_env=ACCOUNT_ENV_DEMO,
            symbol="BTCUSDT",
            broker="binance_demo_usdtm_futures",
            market_type=MARKET_TYPE_FUTURES,
            leverage=1,
            margin_mode="isolated",
            side="long",
            qty=0.003,
            entry_price=48662.10,
            exit_price=None,
            stop_loss=47688.86,
            pnl=None,
            status="closed",
            accounting_status="pending",
            reason="reconciled_fail_close_missing_sl",
            opened_at=t_open,
            closed_at=t_open + timedelta(minutes=1),
        )
        # Trade #2: manual emergency close created late (missed 13:45 open comm & 16:00 funding!)
        tr2 = Trade(
            account_env=ACCOUNT_ENV_DEMO,
            symbol="BTCUSDT",
            broker="binance_demo_usdtm_futures",
            market_type=MARKET_TYPE_FUTURES,
            leverage=1,
            margin_mode="isolated",
            side="long",
            qty=0.003,
            entry_price=48662.10,
            exit_price=48229.80,
            stop_loss=47688.86,
            fee=0.057876,
            funding_paid=0.0,
            pnl=-1.354776,
            status="closed",
            accounting_status="reconciled",
            reason="manual_dashboard_emergency_close",
            opened_at=t_close - timedelta(minutes=2),
            closed_at=t_close,
        )
        # Open TURBOUSDT trade (entry comm & funding not yet synced)
        tr_open = Trade(
            account_env=ACCOUNT_ENV_DEMO,
            symbol="TURBOUSDT",
            broker="binance_demo_usdtm_futures",
            market_type=MARKET_TYPE_FUTURES,
            leverage=3,
            margin_mode="isolated",
            side="long",
            qty=40463.0,
            entry_price=0.0005176,
            stop_loss=0.00050,
            take_profit=0.00055,
            stop_order_id="sl_turbo",
            tp_order_id="tp_turbo",
            fee=0.0,
            funding_paid=0.0,
            status="open",
            opened_at=t_turbo,
        )
        sess.add_all([tr1, tr2, tr_open])
        sess.commit()

        rep = audit_and_repair_closed_trades_from_binance(sess, futures_exchange=ex, apply_repairs=True)
        assert tr1.id in rep["resolved_duplicate_trade_ids"]
        assert tr2.id in rep["repaired_trade_ids"]
        assert rep["unmatched_count"] == 0
        assert rep["open_trades_cost_sync"]["updated_count"] == 1

        sess.refresh(tr1)
        sess.refresh(tr2)
        sess.refresh(tr_open)

        # Trade #1 preserved (NOT deleted!) and transparently marked duplicate
        assert tr1.accounting_status == "reconciled"
        assert tr1.realized_pnl_source == "no_exchange_fill_duplicate_row"
        assert "resolved_no_separate_exchange_fill" in (tr1.reason or "")
        # Trade #2 captured BOTH commissions (0.116270) AND funding (0.014665) -> exact net -1.427836
        assert tr2.fee == pytest.approx(0.116270, abs=1e-4)
        assert tr2.funding_paid == pytest.approx(0.014665, abs=1e-4)
        assert tr2.pnl == pytest.approx(-1.427836, abs=1e-4)
        # Open TURBOUSDT trade captured entry fee & funding
        assert tr_open.fee == pytest.approx(0.010472, abs=1e-5)
        assert tr_open.funding_paid == pytest.approx(0.014300, abs=1e-5)

        rec = reconcile_db_vs_binance_income(sess, futures_exchange=ex, alert_on_mismatch=False)
        assert rec["reconciled"] is True
        assert rec["db_pending_count"] == 0
        assert rec["db_open_costs_usdt"] == pytest.approx(0.0248, abs=0.001)
        assert abs(rec["net_pnl_diff_usdt"]) <= PNL_MISMATCH_TOLERANCE_USDT

        # Genuine unmatched trade on ETHUSDT (no other reconciled ETHUSDT trade) MUST stay pending!
        tr_genuine = Trade(
            account_env=ACCOUNT_ENV_DEMO,
            symbol="ETHUSDT",
            broker="binance_demo_usdtm_futures",
            market_type=MARKET_TYPE_FUTURES,
            leverage=2,
            margin_mode="isolated",
            side="long",
            qty=0.1,
            entry_price=3000.0,
            stop_loss=2900.0,
            status="closed",
            accounting_status="pending",
            reason="reconciled_closed_during_downtime",
            opened_at=t_open,
            closed_at=t_close,
        )
        sess.add(tr_genuine)
        sess.commit()

        rep2 = audit_and_repair_closed_trades_from_binance(sess, futures_exchange=ex, apply_repairs=True)
        assert tr_genuine.id in rep2["unmatched_trade_ids"]
        sess.refresh(tr_genuine)
        assert tr_genuine.accounting_status == "pending"


def test_preflight_check13_verifies_both_sl_and_tp(migrated_db) -> None:
    """Health Check #13 MUST fail if an open futures position lacks TP (not just SL)."""
    with Session(migrated_db) as sess:
        tr = Trade(
            account_env=ACCOUNT_ENV_DEMO,
            symbol="SOLUSDT",
            broker="binance_demo_usdtm_futures",
            market_type=MARKET_TYPE_FUTURES,
            leverage=2,
            margin_mode="isolated",
            side="long",
            qty=1.0,
            entry_price=150.0,
            stop_loss=145.0,
            stop_order_id="sl_ok_1",
            take_profit=160.0,
            tp_order_id=None,  # Missing exchange TP order ID!
            status="open",
        )
        sess.add(tr)
        sess.commit()

        pf_fail = run_system_preflight(sess, notify_on_critical=False)
        chk = next(c for c in pf_fail["checks"] if c["id"] == "stop_loss_protection")
        assert chk["status"] == "Failed"
        assert "tp_order_id" in chk["detail"]

        # Once TP order ID is verified, Check #13 passes and mentions both SL & TP
        tr.tp_order_id = "tp_ok_1"
        sess.commit()
        pf_ok = run_system_preflight(sess, notify_on_critical=False)
        chk_ok = next(c for c in pf_ok["checks"] if c["id"] == "stop_loss_protection")
        assert chk_ok["status"] == "OK"
        assert "stop-loss and take-profit" in chk_ok["detail"].lower()


def test_pnl_mismatch_alert_dedups_to_single_active_db_row(migrated_db) -> None:
    """Repeating pnl_mismatch alerts within 6h MUST update ONE active DB Alert row, not insert duplicates."""
    t0 = datetime(2027, 1, 2, 10, 0, tzinfo=timezone.utc)
    with Session(migrated_db) as sess:
        a1 = dispatch_alert(sess, "CRITICAL", "pnl_mismatch", "Mismatch -$0.57 (scan 1)", now_utc=t0)
        a2 = dispatch_alert(
            sess, "CRITICAL", "pnl_mismatch", "Mismatch -$0.58 (scan 2)", now_utc=t0 + timedelta(minutes=1)
        )
        a3 = dispatch_alert(
            sess, "CRITICAL", "pnl_mismatch", "Mismatch -$0.59 (scan 3)", now_utc=t0 + timedelta(minutes=2)
        )
        assert a1.id == a2.id == a3.id
        rows = list(sess.scalars(select(Alert).where(Alert.category == "pnl_mismatch")).all())
        assert len(rows) == 1
        assert "scan 3" in rows[0].message


def test_clean_deploy_config_and_info_stdout_logging() -> None:
    """Verify exec uvicorn in backend/Dockerfile, stop_grace_period in compose, and INFO stdout handler."""
    repo_root = Path(__file__).resolve().parents[2]
    dockerfile_path = repo_root / "backend" / "Dockerfile"
    if dockerfile_path.is_file():
        assert "exec uvicorn app.main:app" in dockerfile_path.read_text(encoding="utf-8")

    prod_compose_path = repo_root / "docker-compose.prod.yml"
    if prod_compose_path.is_file():
        assert "stop_grace_period: 20s" in prod_compose_path.read_text(encoding="utf-8")

    from app.observability.logging import ensure_trading_bot_logger_ready

    # Even if an external framework disables existing loggers, ensure_trading_bot_logger_ready restores INFO stdout
    trading_bot_logger.disabled = True
    ready = ensure_trading_bot_logger_ready()
    assert ready.disabled is False
    assert ready.level == logging.INFO
    assert len(ready.handlers) >= 1
    assert ready.isEnabledFor(logging.INFO)
