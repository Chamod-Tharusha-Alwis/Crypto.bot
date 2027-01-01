"""Section 3 regression tests: Honest and consistent numbers (Master Prompt v3)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.live_market import (
    fetch_demo_income_reconciliation,
    fetch_live_account_summary,
    fetch_live_positions,
)
from app.db.models import Candle, ModelVersion, Trade
from app.main import create_app
from app.retraining.service import retrain_and_maybe_promote
from app.safety import ACCOUNT_ENV_DEMO, MARKET_TYPE_FUTURES


class _FakeDemoExchangeForSec3:
    """Mock Binance Demo Futures exchange with $5,000 wallet and known income history."""

    def __init__(self, wallet: float = 5000.0, income_rows: list[dict] | None = None):
        self.wallet = wallet
        self.income_rows = income_rows or []

    def fetch_balance(self, params=None):
        return {
            "USDT": {"free": self.wallet, "total": self.wallet},
            "info": {
                "availableBalance": str(self.wallet),
                "totalWalletBalance": str(self.wallet),
                "totalMarginBalance": str(self.wallet),
                "totalUnrealizedProfit": "0.0",
                "totalInitialMargin": "15.0",
            },
        }

    def fetch_positions(self):
        return []

    def fapiPrivateGetIncome(self, params=None):
        return list(self.income_rows)


def test_real_open_risk_computed_from_qty_and_sl_distance(migrated_db):
    """Two small trades with ~$0.75 SL loss each on $5,000 wallet MUST NOT report 2.00% wallet risk."""
    now = datetime.now(timezone.utc)
    with Session(migrated_db) as session:
        session.add(
            Trade(
                symbol="BANANAUSDT",
                market_type=MARKET_TYPE_FUTURES,
                account_env=ACCOUNT_ENV_DEMO,
                broker="binance_demo_futures",
                leverage=3,
                selected_leverage=3,
                margin_mode="isolated",
                side="long",
                qty=10.0,
                entry_price=5.0,
                stop_loss=4.925,  # 10 * 0.075 = $0.75 SL distance + $0.04 fee = $0.79
                take_profit=5.20,
                risk_pct=0.01,  # legacy nominal field that used to inflate open risk!
                status="open",
                strategy_name="mtf_experimental_fallback",
                strategy_version="1.0",
                timeframe="30m",
                confidence=0.58,
                entry_reason="MTF fallback rule",
                opened_at=now,
            )
        )
        session.add(
            Trade(
                symbol="TURBOUSDT",
                market_type=MARKET_TYPE_FUTURES,
                account_env=ACCOUNT_ENV_DEMO,
                broker="binance_demo_futures",
                leverage=2,
                selected_leverage=2,
                margin_mode="isolated",
                side="long",
                qty=1000.0,
                entry_price=0.05,
                stop_loss=0.04925,  # 1000 * 0.00075 = $0.75 SL distance + $0.04 fee = $0.79
                take_profit=0.052,
                risk_pct=0.01,
                status="open",
                strategy_name="unassigned",  # should be normalized to "legacy"
                opened_at=now,
            )
        )
        session.commit()

        summary = fetch_live_account_summary(
            session,
            futures_exchange=_FakeDemoExchangeForSec3(wallet=5000.0),
        )
        # Actual SL risk = ~$1.58 (NOT 2.00% of $5,000 = $100!)
        assert 1.50 <= summary["actual_open_risk_usdt"] <= 1.70
        assert summary["actual_open_risk_pct_wallet"] < 0.001  # ~0.03%, nowhere near 2.00%
        assert summary["total_open_risk_pct"] == summary["actual_open_risk_pct_wallet"]
        assert 0.015 <= summary["actual_open_risk_pct_budget"] <= 0.017  # ~1.58% of $100 budget
        assert "$5,000.00" in summary["open_risk_explanation"]
        assert "$100.00" in summary["open_risk_explanation"]

        # Verify live positions: fallback trade is rule_score, unassigned is normalized to legacy
        positions = fetch_live_positions(
            session,
            mark_prices_override={"BANANAUSDT": 5.02, "TURBOUSDT": 0.0501},
            futures_exchange=_FakeDemoExchangeForSec3(wallet=5000.0),
        )
        by_sym = {p["symbol"]: p for p in positions}
        assert by_sym["BANANAUSDT"]["score_source"] == "rule_score"
        assert by_sym["BANANAUSDT"]["timeframe"] == "30m"
        assert by_sym["TURBOUSDT"]["strategy_name"] == "legacy"
        assert by_sym["TURBOUSDT"]["score_source"] == "rule_score"


def test_income_reconciliation_matches_and_flags_diffs(migrated_db):
    """Binance Demo /fapi/v1/income reconciles against DB closed trades cleanly."""
    now = datetime.now(timezone.utc)
    with Session(migrated_db) as session:
        session.add(
            Trade(
                symbol="BTCUSDT",
                market_type=MARKET_TYPE_FUTURES,
                account_env=ACCOUNT_ENV_DEMO,
                broker="binance_demo_futures",
                leverage=2,
                margin_mode="isolated",
                side="long",
                qty=0.01,
                entry_price=60000.0,
                exit_price=60500.0,
                stop_loss=59000.0,
                fee=0.48,
                funding_paid=0.02,
                pnl=4.50,
                status="closed",
                strategy_name="legacy",
                opened_at=now - timedelta(hours=2),
                closed_at=now - timedelta(hours=1),
            )
        )
        session.commit()

        matching_ex = _FakeDemoExchangeForSec3(
            income_rows=[
                {"incomeType": "REALIZED_PNL", "income": "5.00"},
                {"incomeType": "COMMISSION", "income": "-0.48"},
                {"incomeType": "FUNDING_FEE", "income": "-0.02"},
            ]
        )
        rec = fetch_demo_income_reconciliation(session, futures_exchange=matching_ex)
        assert rec["exchange_income_available"] is True
        assert rec["reconciled"] is True
        assert abs(rec["net_pnl_diff_usdt"]) < 0.01
        assert rec["db_closed_count"] == 1

        diff_ex = _FakeDemoExchangeForSec3(
            income_rows=[
                {"incomeType": "REALIZED_PNL", "income": "12.00"},
                {"incomeType": "COMMISSION", "income": "-0.48"},
            ]
        )
        rec2 = fetch_demo_income_reconciliation(session, futures_exchange=diff_ex)
        assert rec2["reconciled"] is False
        assert rec2["net_pnl_diff_usdt"] > 6.0


def test_reconcile_income_endpoint_requires_auth(migrated_db):
    client = TestClient(create_app())
    r_unauth = client.get("/api/account/reconcile-income")
    assert r_unauth.status_code == 401


def test_retraining_skips_when_closed_candle_data_unchanged(migrated_db):
    """Two training runs back-to-back on identical closed candles MUST store only 1 ModelVersion."""
    rng = np.random.default_rng(7)
    base_time = datetime(2025, 1, 1, 0, 0, tzinfo=timezone.utc)
    price = 50000.0
    candles = []
    for i in range(420):
        ret = float(rng.normal(0.0002, 0.004))
        open_p = price
        close_p = max(1000.0, price * (1.0 + ret))
        high_p = max(open_p, close_p) * 1.002
        low_p = min(open_p, close_p) * 0.998
        ot = base_time + timedelta(hours=i)
        ct = ot + timedelta(hours=1)
        candles.append(
            Candle(
                symbol="BTCUSDT",
                market_type=MARKET_TYPE_FUTURES,
                timeframe="1h",
                open_time=ot,
                close_time=ct,
                open=open_p,
                high=high_p,
                low=low_p,
                close=close_p,
                volume=100.0 + float(rng.uniform(0, 50)),
                source="binance_demo",
            )
        )
        price = close_p

    with Session(migrated_db) as session:
        session.add_all(candles)
        session.commit()

        mv1 = retrain_and_maybe_promote(session, symbol="BTCUSDT", market_type=MARKET_TYPE_FUTURES, timeframe="1h")
        count_after_1 = int(
            session.scalar(
                select(func.count()).select_from(ModelVersion).where(
                    ModelVersion.symbol == "BTCUSDT",
                    ModelVersion.market_type == MARKET_TYPE_FUTURES,
                )
            )
            or 0
        )
        assert count_after_1 == 1

        # Second run 1 minute later with ZERO new candles -> MUST skip cleanly and return mv1!
        mv2 = retrain_and_maybe_promote(session, symbol="BTCUSDT", market_type=MARKET_TYPE_FUTURES, timeframe="1h")
        count_after_2 = int(
            session.scalar(
                select(func.count()).select_from(ModelVersion).where(
                    ModelVersion.symbol == "BTCUSDT",
                    ModelVersion.market_type == MARKET_TYPE_FUTURES,
                )
            )
            or 0
        )
        assert count_after_2 == 1
        assert mv2.id == mv1.id
        assert mv2.version_tag == mv1.version_tag
