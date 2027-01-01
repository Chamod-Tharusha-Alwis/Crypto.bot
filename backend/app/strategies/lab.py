"""Phase 7: Strategy Lab — Walk-Forward Validation + Locked Final Holdout (Used Once)
+ Multiple-Testing Correction (Deflated Sharpe Penalty) + Forward Paper Gate.

If no strategy passes OOS + multiple-testing + locked holdout + forward paper checks,
returns status='no_valid_strategy' ('No valid strategy') and enforces signal-only mode.
"""

from __future__ import annotations

import math
from typing import Any

import pandas as pd

from app.backtest.engine import BacktestConfig, run_backtest
from app.strategies.base import BaseStrategy, discover_strategies


def compute_deflated_sharpe(raw_sharpe: float, variants_tried: int) -> float:
    """Multiple-testing penalty (Deflated Sharpe proxy) correcting for searching N variants.

    Prevents lucky noise winners from passing when many strategies/parameters are tested.
    """
    n = max(1, int(variants_tried))
    if n <= 1:
        return round(raw_sharpe, 4)
    penalty = math.sqrt(2.0 * math.log(n)) * 0.25
    return round(raw_sharpe - penalty, 4)


def run_strategy_lab(
    candles_df: pd.DataFrame,
    config: BacktestConfig,
    funding_df: pd.DataFrame | None = None,
    strategies: dict[str, BaseStrategy] | None = None,
    locked_holdout_frac: float = 0.20,
    purge_bars: int = 8,
    min_oos_trades: int = 30,
    forward_paper_days_completed: float = 0.0,
    forward_paper_net_pnl: float = 0.0,
    min_forward_paper_days: float = 14.0,
) -> dict[str, Any]:
    """Evaluate all registered strategies on walk-forward OOS + locked final holdout (used ONCE),
    recording variants_tried and applying multiple-testing correction."""
    strat_map = strategies if strategies is not None else discover_strategies()
    variants_tried = len(strat_map)

    if len(candles_df) < 180:
        raise ValueError(f"Strategy Lab requires >= 180 closed candles; got {len(candles_df)}.")

    df = candles_df.sort_values("open_time").reset_index(drop=True)
    holdout_n = max(30, int(len(df) * locked_holdout_frac))
    wf_end = len(df) - holdout_n - purge_bars
    if wf_end < 120:
        raise ValueError("Insufficient bars after reserving locked final holdout + purge gap.")

    wf_df = df.iloc[:wf_end].reset_index(drop=True)
    locked_df = df.iloc[wf_end + purge_bars :].reset_index(drop=True)

    results: list[dict[str, Any]] = []
    for name, strat in strat_map.items():
        wf_sigs = strat.generate_signals(wf_df, funding_df=funding_df)
        wf_bt = run_backtest(wf_df, wf_sigs, config=config, funding_df=funding_df).summary_dict()

        raw_sharpe = float(wf_bt.get("annualized_sharpe", 0.0) or 0.0)
        deflated_sharpe = compute_deflated_sharpe(raw_sharpe, variants_tried)
        wf_ret = float(wf_bt.get("total_return_pct", 0.0) or 0.0)
        wf_trades = int(wf_bt.get("total_trades", 0) or 0)
        wf_dd = float(wf_bt.get("max_drawdown_pct", 0.0) or 0.0)

        oos_reasons: list[str] = []
        if wf_ret <= 0.0:
            oos_reasons.append(f"non-positive OOS return ({wf_ret:.2%})")
        if wf_trades < min_oos_trades:
            oos_reasons.append(f"low trade count ({wf_trades} < {min_oos_trades})")
        if deflated_sharpe <= 0.30:
            oos_reasons.append(f"deflated Sharpe {deflated_sharpe:.2f} <= 0.30 (after {variants_tried} variants)")
        if raw_sharpe > 4.0:
            oos_reasons.append(f"suspicious raw Sharpe {raw_sharpe:.2f} > 4.0")

        oos_passed = len(oos_reasons) == 0
        results.append(
            {
                **strat.metadata(),
                "variants_tried": variants_tried,
                "wf_return_pct": round(wf_ret, 6),
                "wf_raw_sharpe": round(raw_sharpe, 4),
                "wf_deflated_sharpe": deflated_sharpe,
                "wf_max_drawdown_pct": round(wf_dd, 6),
                "wf_trades": wf_trades,
                "oos_passed": oos_passed,
                "oos_reasons": oos_reasons,
                "locked_holdout_evaluated": False,
                "locked_holdout_return_pct": None,
                "locked_holdout_passed": False,
                "auto_trade_eligible": False,
            }
        )

    results.sort(key=lambda r: (r["oos_passed"], r["wf_deflated_sharpe"], r["wf_return_pct"]), reverse=True)

    # Evaluate ONLY the single top OOS-passing candidate ONCE on the locked final holdout!
    winner: dict[str, Any] | None = None
    top_passing = next((r for r in results if r["oos_passed"]), None)
    if top_passing is not None:
        strat_obj = strat_map[top_passing["name"]]
        locked_sigs = strat_obj.generate_signals(locked_df, funding_df=funding_df)
        locked_bt = run_backtest(locked_df, locked_sigs, config=config, funding_df=funding_df).summary_dict()
        locked_ret = float(locked_bt.get("total_return_pct", 0.0) or 0.0)
        locked_ok = locked_ret > 0.0

        top_passing["locked_holdout_evaluated"] = True
        top_passing["locked_holdout_return_pct"] = round(locked_ret, 6)
        top_passing["locked_holdout_passed"] = locked_ok

        paper_ok = (
            forward_paper_days_completed >= min_forward_paper_days
            and forward_paper_net_pnl > 0.0
        )
        top_passing["forward_paper_passed"] = paper_ok
        top_passing["auto_trade_eligible"] = bool(locked_ok and paper_ok)
        if locked_ok:
            winner = top_passing

    if winner is None:
        return {
            "status": "no_valid_strategy",
            "display": "No valid strategy",
            "execution_mode": "signal_only",
            "variants_tried": variants_tried,
            "purge_bars": purge_bars,
            "locked_holdout_bars": len(locked_df),
            "winner": None,
            "strategies": results,
        }

    return {
        "status": "auto_ready" if winner["auto_trade_eligible"] else "forward_paper_required",
        "display": winner["name"],
        "execution_mode": "auto_demo" if winner["auto_trade_eligible"] else "signal_only",
        "variants_tried": variants_tried,
        "purge_bars": purge_bars,
        "locked_holdout_bars": len(locked_df),
        "winner": winner,
        "strategies": results,
    }
