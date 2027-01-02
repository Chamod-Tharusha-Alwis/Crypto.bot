"""Phase 2 tests: Exact Binance trade accounting backfill (including reconciled_closed_during_downtime),
'pending' display (never fake $0.00), strict $0.05 PnL mismatch alert, and restart/crash diagnostics."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.reports import get_profit_report
from app.db.models import Alert, Trade
from app.runtime.accounting import (
    PNL_MISMATCH_TOLERANCE_USDT,
    backfill_all_pending_closed_trades,
    reconcile_db_vs_binance_income,
)
from app.runtime.lifecycle import record_app_clean_shutdown, record_app_startup
from app.safety import ACCOUNT_ENV_DEMO, MARKET_TYPE_FUTURES


class _FakeBinanceHistoryExchange:
    def __init__(self, my_trades=None, income_rows=None, fail=False):
        self.my_trades = my_trades or []
        self.income_rows = income_rows or []
        self.fail = fail

    def fetch_my_trades(self, symbol, since=None, limit=200):
        if self.fail:
            raise RuntimeError("Exchange history offline")
        return list(self.my_trades)

    def fapiPrivateGetIncome(self, params=None):
        if self.fail:
            raise RuntimeError("Income API offline")
        itype = (params or {}).get("incomeType")
        if itype:
            return [r for r in self.income_rows if r.get("incomeType") == itype]
        return list(self.income_rows)


def test_backfill_reconciled_closed_during_downtime_and_pending_never_fakes_zero(migrated_db) -> None:
    """1. Closed downtime trade with NULL exit_price/pnl stays 'pending' (NOT $0.00) when exchange offline.
    2. Once Binance history is available, backfills real exit_price, fees, funding, and net PnL."""
    opened = datetime(2027, 1, 2, 1, 0, 0, tzinfo=timezone.utc)
    closed_ts = datetime(2027, 1, 2, 2, 9, 1, tzinfo=timezone.utc)
    close_ms = int(closed_ts.timestamp() * 1000)

    with Session(migrated_db) as session:
        tr = Trade(
            account_env=ACCOUNT_ENV_DEMO,
            symbol="1000CHEEMSUSDT",
            market_type=MARKET_TYPE_FUTURES,
            broker="binance_demo_usdtm_futures",
            leverage=3,
            selected_leverage=3,
            margin_mode="isolated",
            side="long",
            qty=178038.0,
            entry_price=0.0002750,
            exit_price=None,
            stop_loss=0.0002680,
            take_profit=0.0002847,
            pnl=None,
            status="closed",
            accounting_status="pending",
            reason="reconciled_closed_during_downtime",
            strategy_name="mtf_experimental_fallback",
            opened_at=opened,
            closed_at=closed_ts,
        )
        session.add(tr)
        session.commit()

        # 1. Offline exchange -> stays strictly 'pending', report shows pnl=None (NEVER $0.00!)
        bf_off = backfill_all_pending_closed_trades(
            session, futures_exchange=_FakeBinanceHistoryExchange(fail=True)
        )
        assert bf_off["backfilled_count"] == 0
        assert bf_off["still_pending_count"] == 1

        rep_pending = get_profit_report(session, range_key="all", now_utc=closed_ts + timedelta(hours=1))
        assert rep_pending["summary"]["pending_trades"] == 1
        assert rep_pending["trades"][0]["accounting_status"] == "pending"
        assert rep_pending["trades"][0]["exit_price"] is None
        assert rep_pending["trades"][0]["pnl"] is None
        assert rep_pending["trades"][0]["unproven"] is True

        # 2. Online Binance history -> backfills exact 1000CHEEMSUSDT fill (178038 @ 0.0002847) + fees + funding!
        ex_ok = _FakeBinanceHistoryExchange(
            my_trades=[
                {
                    "timestamp": int(opened.timestamp() * 1000),
                    "side": "buy",
                    "amount": 178038.0,
                    "price": 0.0002750,
                    "fee": {"cost": 0.0196},
                    "info": {"realizedPnl": "0"},
                },
                {
                    "timestamp": close_ms,
                    "side": "sell",
                    "amount": 178038.0,
                    "price": 0.0002847,
                    "fee": {"cost": 0.0203},
                    "info": {"realizedPnl": "1.7269686"},
                },
            ],
            income_rows=[
                {"incomeType": "FUNDING_FEE", "income": "-0.0050"},
                {"incomeType": "REALIZED_PNL", "income": "1.7269686"},
                {"incomeType": "COMMISSION", "income": "-0.0399"},
            ],
        )
        bf_ok = backfill_all_pending_closed_trades(session, futures_exchange=ex_ok)
        assert bf_ok["backfilled_count"] == 1
        assert bf_ok["still_pending_count"] == 0

        session.refresh(tr)
        assert tr.accounting_status == "reconciled"
        assert tr.realized_pnl_source == "binance_history"
        assert tr.exit_price == pytest.approx(0.0002847, rel=1e-6)
        assert tr.fee == pytest.approx(0.0399, abs=1e-5)
        assert tr.funding_paid == pytest.approx(0.0050, abs=1e-5)
        # Net PnL = 1.7269686 - 0.0399 - 0.0050 = 1.6820686
        assert tr.pnl == pytest.approx(1.6820686, abs=1e-4)

        # 3. DB vs Binance income reconciles strictly within $0.05!
        rec = reconcile_db_vs_binance_income(session, futures_exchange=ex_ok, alert_on_mismatch=True)
        assert rec["reconciled"] is True
        assert abs(rec["net_pnl_diff_usdt"]) <= PNL_MISMATCH_TOLERANCE_USDT


def test_pnl_mismatch_exceeding_5_cents_triggers_critical_alert(migrated_db) -> None:
    """DB vs Binance income diff > $0.05 (e.g. $0.12) MUST mark reconciled=False and emit CRITICAL pnl_mismatch alert."""
    now = datetime.now(timezone.utc)
    with Session(migrated_db) as session:
        session.add(
            Trade(
                account_env=ACCOUNT_ENV_DEMO,
                symbol="BTCUSDT",
                market_type=MARKET_TYPE_FUTURES,
                broker="binance_demo_usdtm_futures",
                leverage=2,
                margin_mode="isolated",
                side="long",
                qty=0.01,
                entry_price=50000.0,
                exit_price=50100.0,
                stop_loss=49000.0,
                fee=0.40,
                funding_paid=0.0,
                pnl=0.60,
                status="closed",
                accounting_status="reconciled",
                opened_at=now - timedelta(hours=1),
                closed_at=now,
            )
        )
        session.commit()

        # Exchange net income = 1.12 - 0.40 = 0.72 -> diff = $0.12 (> $0.05 tolerance!)
        ex_diff = _FakeBinanceHistoryExchange(
            income_rows=[
                {"incomeType": "REALIZED_PNL", "income": "1.12"},
                {"incomeType": "COMMISSION", "income": "-0.40"},
            ]
        )
        rec = reconcile_db_vs_binance_income(session, futures_exchange=ex_diff, alert_on_mismatch=True)
        assert rec["reconciled"] is False
        assert rec["net_pnl_diff_usdt"] == pytest.approx(0.12, abs=1e-4)

        alerts = list(session.scalars(select(Alert).where(Alert.category == "pnl_mismatch")).all())
        assert len(alerts) == 1
        assert alerts[0].severity == "CRITICAL"


def test_lifecycle_diagnostics_detects_clean_shutdown_vs_unexpected_restart(migrated_db) -> None:
    """Clean shutdown -> clean_start on next boot; missing clean shutdown -> unexpected_restart alert!"""
    with Session(migrated_db) as session:
        b1 = record_app_startup(session)
        assert b1["unexpected_restart_detected"] is False
        assert b1["total_boots"] == 1

        # Clean shutdown -> next boot is clean!
        record_app_clean_shutdown(session)
        b2 = record_app_startup(session)
        assert b2["unexpected_restart_detected"] is False
        assert b2["total_boots"] == 2

        # Crash / OOM kill (NO record_app_clean_shutdown!) -> next boot detects unexpected restart!
        b3 = record_app_startup(session)
        assert b3["unexpected_restart_detected"] is True
        assert b3["previous_shutdown_clean"] is False
        assert b3["total_boots"] == 3
        alerts = list(session.scalars(select(Alert).where(Alert.category == "unexpected_restart")).all())
        assert len(alerts) == 1
