"""Phase 6 tests: Early Exit triggers, alert_only default, auto reduce-only execution,
partial-fill & API-failure SL preservation, and with-vs-without early exit backtest comparison."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest
from sqlalchemy.orm import Session

from app.backtest.engine import BacktestConfig
from app.db.models import Alert, Trade
from app.risk.early_exit import (
    EarlyExitContext,
    compare_backtest_with_and_without_early_exit,
    evaluate_early_exit_triggers,
    execute_early_exit,
)
from app.safety import ACCOUNT_ENV_DEMO, MARKET_TYPE_FUTURES


def _open_demo_trade(now: datetime) -> Trade:
    return Trade(
        account_env=ACCOUNT_ENV_DEMO,
        symbol="SOLUSDT",
        broker="binance_demo_usdtm_futures",
        market_type=MARKET_TYPE_FUTURES,
        leverage=2,
        selected_leverage=2,
        margin_mode="isolated",
        side="long",
        qty=2.0,
        entry_price=150.0,
        stop_loss=144.0,
        take_profit=162.0,
        stop_order_id="sl-9001",
        max_hold_until=now + timedelta(hours=12),
        status="open",
    )


def test_all_6_early_exit_triggers_fire_accurately() -> None:
    now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    tr = _open_demo_trade(now)

    # Calm healthy market -> no exit
    clean = evaluate_early_exit_triggers(tr, EarlyExitContext(now_utc=now, mark_price=151.0))
    assert clean.should_exit is False

    # Trigger 1: strong opposite signal
    a1 = evaluate_early_exit_triggers(
        tr, EarlyExitContext(now_utc=now, mark_price=151.0, opposite_signal_confidence=0.80)
    )
    assert a1.should_exit and "strong_opposite_signal" in a1.triggers

    # Trigger 2: safety PAUSE & coin hack
    a2 = evaluate_early_exit_triggers(
        tr, EarlyExitContext(now_utc=now, mark_price=151.0, safety_decision="PAUSE")
    )
    assert a2.should_exit and "safety_filter_pause" in a2.triggers
    a2b = evaluate_early_exit_triggers(
        tr, EarlyExitContext(now_utc=now, mark_price=151.0, paused_symbols=("SOLUSDT",))
    )
    assert a2b.should_exit and "coin_specific_hack" in a2b.triggers

    # Trigger 3: abnormal volume + adverse price spike
    a3 = evaluate_early_exit_triggers(
        tr, EarlyExitContext(now_utc=now, mark_price=146.0, volume_zscore=5.2, adverse_bar_return_pct=0.06, atr_pct=0.015)
    )
    assert a3.should_exit and "abnormal_volume_spike" in a3.triggers and "abnormal_price_spike" in a3.triggers

    # Trigger 4: spread & adverse funding jump
    a4 = evaluate_early_exit_triggers(
        tr, EarlyExitContext(now_utc=now, mark_price=150.0, spread_bps=45.0, funding_rate_8h=0.0015)
    )
    assert a4.should_exit and "spread_jump" in a4.triggers and "funding_jump" in a4.triggers

    # Trigger 5 & 6: max holding time & stale data
    a56 = evaluate_early_exit_triggers(
        tr, EarlyExitContext(now_utc=now + timedelta(hours=13), mark_price=150.0, data_age_minutes=150.0)
    )
    assert a56.should_exit and "max_holding_time" in a56.triggers and "stale_data" in a56.triggers


def test_early_exit_modes_reduce_only_partial_fill_and_api_failure_sl_preservation(migrated_db) -> None:
    now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)

    class _FakeEx:
        urls = {"api": {"fapiPrivate": "https://demo-fapi.binance.com/fapi/v1"}}

        def __init__(self, mode: str) -> None:
            self.mode = mode
            self.orders: list[dict] = []
            self.canceled = False

        def create_order(self, symbol, type, side, amount, params=None):
            if self.mode == "fail":
                raise RuntimeError("exchange timeout")
            self.orders.append({"symbol": symbol, "side": side, "amount": amount, "params": params})
            if self.mode == "partial":
                return {"id": "ee-p1", "filled": amount * 0.5, "average": 149.0}
            return {"id": "ee-full", "filled": amount, "average": 152.0}

        def cancel_all_orders(self, _sym):
            self.canceled = True

    with Session(migrated_db) as s:
        tr = _open_demo_trade(now)
        s.add(tr)
        s.commit()

        assess = evaluate_early_exit_triggers(
            tr, EarlyExitContext(now_utc=now, mark_price=152.0, safety_decision="PAUSE")
        )

        # 1. Default alert_only logs alert & keeps trade open
        r_alert = execute_early_exit(s, tr, assess, mode="alert_only", now_utc=now)
        assert r_alert["action"] == "alert_only"
        s.refresh(tr)
        assert tr.status == "open"

        # 2. Auto mode API failure keeps trade OPEN and preserves SL (never cancels!)
        ex_fail = _FakeEx("fail")
        r_fail = execute_early_exit(s, tr, assess, mode="auto", exchange=ex_fail, now_utc=now)
        assert r_fail["action"] == "failed_sl_preserved"
        assert ex_fail.canceled is False
        s.refresh(tr)
        assert tr.status == "open" and tr.stop_order_id == "sl-9001"

        # 3. Auto mode partial fill updates qty to remaining & preserves SL!
        ex_part = _FakeEx("partial")
        r_part = execute_early_exit(s, tr, assess, mode="auto", exchange=ex_part, now_utc=now)
        assert r_part["action"] == "partial_fill_sl_preserved"
        assert ex_part.orders[0]["params"] == {"reduceOnly": True}
        assert ex_part.canceled is False
        s.refresh(tr)
        assert tr.status == "open" and tr.qty == pytest.approx(1.0)

        # 4. Auto mode full close uses reduceOnly, cancels leftover TP/SL, and logs reason!
        ex_full = _FakeEx("full")
        r_full = execute_early_exit(s, tr, assess, mode="auto", exchange=ex_full, now_utc=now)
        assert r_full["action"] == "closed_early_exit"
        assert ex_full.orders[0]["params"] == {"reduceOnly": True}
        assert ex_full.canceled is True
        s.refresh(tr)
        assert tr.status == "closed"
        assert tr.reason == "early_exit_safety_filter_pause"
        assert tr.pnl == pytest.approx(2.0)


def test_backtest_comparison_with_and_without_early_exit() -> None:
    n = 160
    t0 = datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc)
    rng = np.random.default_rng(19)
    rets = rng.normal(0.0003, 0.005, size=n)
    rets[40] = -0.045  # sharp adverse spike mid-position
    close = 100.0 * np.exp(np.cumsum(rets))
    open_ = np.roll(close, 1)
    open_[0] = 100.0
    vol = np.full(n, 500.0)
    vol[40] = 6000.0  # abnormal volume spike
    df = pd.DataFrame(
        {
            "open_time": [t0 + timedelta(hours=i) for i in range(n)],
            "close_time": [t0 + timedelta(hours=i + 1) for i in range(n)],
            "open": open_,
            "high": np.maximum(open_, close) * 1.003,
            "low": np.minimum(open_, close) * 0.997,
            "close": close,
            "volume": vol,
        }
    )
    signals = pd.Series([1 if 15 <= i <= 90 else 0 for i in range(n)])
    cfg = BacktestConfig(symbol="SOLUSDT", market_type=MARKET_TYPE_FUTURES, leverage=2)
    cmp = compare_backtest_with_and_without_early_exit(df, signals, cfg, max_hold_bars=24)
    assert cmp["winner"] in ("with_early_exit", "without_early_exit", "tie")
    assert cmp["early_exit_triggers_count"] >= 1
    assert "total_return_pct" in cmp["without_early_exit"]
    assert "total_return_pct" in cmp["with_early_exit"]
