"""Tests for Module 3: Backtester fees, spread, slippage, funding rates, liquidation,
1% risk sizing invariance across leverage, spot long-only, and zero look-ahead execution."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from app.backtest.engine import BacktestConfig, run_backtest
from app.safety import MARKET_TYPE_FUTURES, MARKET_TYPE_SPOT, SafetyViolationError


def _make_bars(rows: list[tuple[float, float, float, float]], start_hour: int = 0) -> pd.DataFrame:
    t0 = datetime(2026, 5, 1, start_hour, 0, tzinfo=timezone.utc)
    return pd.DataFrame(
        [
            {
                "open_time": t0 + timedelta(hours=i),
                "close_time": t0 + timedelta(hours=i + 1),
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": 100.0,
                "atr_14": 1.0,
            }
            for i, (o, h, l, c) in enumerate(rows)
        ]
    )


def test_exact_pnl_with_fees_spread_slippage_and_next_bar_open_execution() -> None:
    # Bar 0 emits signal=1 at close -> MUST fill at Bar 1 open (100.0), NOT Bar 0 close!
    # Bar 1 emits signal=0 at close -> exits at Bar 2 open (110.0).
    df = _make_bars(
        [
            (90.0, 95.0, 89.0, 92.0),  # signal=1
            (100.0, 112.0, 99.0, 110.0),  # entry at open=100, signal=0
            (110.0, 111.0, 109.0, 110.0),  # exit at open=110
        ],
        start_hour=1,  # avoid 00:00/08:00 funding so we isolate fee+spread+slippage
    )
    cfg = BacktestConfig(
        market_type=MARKET_TYPE_FUTURES,
        leverage=2,
        initial_equity=10_000.0,
        fee_rate=0.001,  # 10 bps per side
        spread_bps=20.0,  # 10 bps half-spread per side
        slippage_bps=10.0,  # 10 bps slippage per side -> total 20 bps adverse per side
        sl_atr_mult=2.0,  # SL distance = 2.0 -> 1% risk = $100 -> qty = 50
        default_funding_rate_8h=0.0,
    )
    res = run_backtest(df, [1, 0, 0], config=cfg)
    assert res.total_trades == 1
    tr = res.trades[0]

    # Entry fill = 100 * (1 + 0.002) = 100.2; Exit fill = 110 * (1 - 0.002) = 109.78
    assert tr.entry_price == pytest.approx(100.2)
    assert tr.exit_price == pytest.approx(109.78)
    assert tr.qty == pytest.approx(50.0)
    expected_fee = (50.0 * 100.2 * 0.001) + (50.0 * 109.78 * 0.001)
    expected_pnl = (109.78 - 100.2) * 50.0 - expected_fee
    assert tr.fee == pytest.approx(expected_fee)
    assert tr.pnl == pytest.approx(expected_pnl)
    assert res.final_equity == pytest.approx(10_000.0 + expected_pnl)


def test_leverage_does_not_increase_trade_risk() -> None:
    # Identical trade with 1x, 2x, 3x leverage: stopped out -> dollar loss MUST be identical (~1%)!
    df = _make_bars(
        [
            (100.0, 101.0, 99.0, 100.0),  # signal=1
            (100.0, 101.0, 95.0, 96.0),  # enters at 100, SL at 98 hit intra-bar!
            (96.0, 97.0, 95.0, 96.0),
        ],
        start_hour=1,
    )
    pnls = []
    qtys = []
    for lev in (1, 2, 3):
        cfg = BacktestConfig(
            market_type=MARKET_TYPE_FUTURES,
            leverage=lev,
            initial_equity=10_000.0,
            fee_rate=0.0,
            spread_bps=0.0,
            slippage_bps=0.0,
            sl_atr_mult=2.0,
            default_funding_rate_8h=0.0,
        )
        res = run_backtest(df, [1, 0, 0], config=cfg)
        assert res.total_trades == 1
        assert res.trades[0].exit_reason == "stop_loss"
        qtys.append(res.trades[0].qty)
        pnls.append(res.trades[0].pnl)

    # All 3 leverages size identically to 50 units and lose exactly -$100 (1% of $10,000)
    assert qtys == pytest.approx([50.0, 50.0, 50.0])
    assert pnls == pytest.approx([-100.0, -100.0, -100.0])


def test_funding_rate_applied_on_perpetual_long_and_short() -> None:
    # Hold across 08:00 UTC funding timestamp with known positive funding rate (0.001 = 10 bps).
    df = _make_bars(
        [
            (100.0, 100.5, 99.5, 100.0),  # 06:00 signal
            (100.0, 100.5, 99.5, 100.0),  # 07:00 entry
            (100.0, 100.5, 99.5, 100.0),  # 08:00 FUNDING BAR
            (100.0, 100.5, 99.5, 100.0),  # 09:00 exit
        ],
        start_hour=6,
    )
    funding_df = pd.DataFrame(
        [
            {
                "funding_time": datetime(2026, 5, 1, 8, 0, tzinfo=timezone.utc),
                "funding_rate": 0.001,
            }
        ]
    )
    cfg = BacktestConfig(
        market_type=MARKET_TYPE_FUTURES,
        leverage=2,
        fee_rate=0.0,
        spread_bps=0.0,
        slippage_bps=0.0,
        sl_atr_mult=2.0,
    )
    res_long = run_backtest(df, [1, 1, 0, 0], config=cfg, funding_df=funding_df)
    res_short = run_backtest(df, [-1, -1, 0, 0], config=cfg, funding_df=funding_df)

    # Qty = 50, notional = 5000, funding = 5000 * 0.001 = $5.00
    # Long pays +5.0 (PnL = -5.0); Short receives -5.0 (PnL = +5.0)
    assert res_long.total_funding_paid == pytest.approx(5.0)
    assert res_long.trades[0].pnl == pytest.approx(-5.0)
    assert res_short.total_funding_paid == pytest.approx(-5.0)
    assert res_short.trades[0].pnl == pytest.approx(5.0)


def test_isolated_liquidation_on_extreme_gap() -> None:
    # 3x long entered at 100.0 -> isolated liquidation price = 100*(1 - 1/3 + 0.004) = 67.0667
    # Next bar gaps directly to open=60.0 (past BOTH SL and liquidation) -> liquidated!
    df = _make_bars(
        [
            (100.0, 100.5, 99.5, 100.0),  # signal=1
            (100.0, 100.5, 99.5, 100.0),  # enter at 100.0
            (60.0, 62.0, 58.0, 60.0),  # massive crash gap past liquidation
        ],
        start_hour=1,
    )
    cfg = BacktestConfig(
        market_type=MARKET_TYPE_FUTURES,
        leverage=3,
        initial_equity=10_000.0,
        fee_rate=0.0,
        spread_bps=0.0,
        slippage_bps=0.0,
        sl_atr_mult=2.0,
        default_funding_rate_8h=0.0,
    )
    res = run_backtest(df, [1, 1, 1], config=cfg)
    assert res.liquidations == 1
    assert res.trades[0].liquidated is True
    assert res.trades[0].exit_reason == "liquidation"
    # Loss capped at isolated margin = (50 * 100) / 3 = $1666.67 (never wipes whole $10,000 account)
    assert res.trades[0].pnl == pytest.approx(-(50.0 * 100.0) / 3.0)
    assert res.final_equity == pytest.approx(10_000.0 - (50.0 * 100.0) / 3.0)


def test_spot_backtest_forbids_shorts_and_leverage() -> None:
    df = _make_bars(
        [
            (100.0, 101.0, 99.0, 100.0),
            (100.0, 101.0, 99.0, 100.0),
            (95.0, 96.0, 94.0, 95.0),
        ],
        start_hour=1,
    )
    # Leverage > 1x rejected on spot
    with pytest.raises(SafetyViolationError):
        BacktestConfig(market_type=MARKET_TYPE_SPOT, leverage=2, margin_mode="cash")

    # Short signals (-1) produce zero trades on spot
    spot_cfg = BacktestConfig(market_type=MARKET_TYPE_SPOT, leverage=1, margin_mode="cash")
    res = run_backtest(df, [-1, -1, -1], config=spot_cfg)
    assert res.total_trades == 0
    assert res.final_equity == pytest.approx(10_000.0)
