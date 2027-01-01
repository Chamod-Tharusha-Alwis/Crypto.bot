"""Portfolio-level non-overridable risk engine for the multi-coin USDT-M futures scanner.

Enforces:
- Maximum 5 open trades, strictly 1 per coin.
- Total open risk <= 3% of equity, at most 1% risk per trade (leverage NEVER increases risk).
- 3% UTC daily loss limit & persistent kill switch.
- Default 2x leverage, hard max 5x, isolated margin, one-way mode, pre-liquidation SL.
- Correlation cap blocking highly correlated stacked exposure.
"""

from __future__ import annotations

from dataclasses import dataclass
import math

import numpy as np
import pandas as pd

from app.safety import (
    DEFAULT_MAX_CORRELATION,
    FUTURES_DEFAULT_LEVERAGE,
    FUTURES_REQUIRED_MARGIN_MODE,
    FUTURES_REQUIRED_POSITION_MODE,
    MARKET_TYPE_FUTURES,
    MAX_DAILY_LOSS_PCT,
    MAX_OPEN_TRADES,
    MAX_OPEN_TRADES_PER_COIN,
    MAX_RISK_PER_TRADE_PCT,
    MAX_SAME_DIRECTION_ALTCOINS,
    MAX_TOTAL_MARGIN_FRACTION,
    MAX_TOTAL_OPEN_RISK_PCT,
    SafetyViolationError,
    assert_market_config,
    assert_stop_before_liquidation,
)


@dataclass(frozen=True)
class OpenPositionSpec:
    symbol: str
    side: str  # "long" or "short"
    risk_pct: float
    entry_price: float
    stop_loss: float
    take_profit: float
    qty: float


@dataclass(frozen=True)
class PortfolioRiskDecision:
    approved: bool
    reason: str
    symbol: str
    side: str
    qty: float = 0.0
    risk_pct: float = 0.0
    risk_amount: float = 0.0
    entry_price: float = 0.0
    stop_loss: float = 0.0
    take_profit: float = 0.0
    liquidation_price: float | None = None
    leverage: int = FUTURES_DEFAULT_LEVERAGE
    max_correlation: float = 0.0
    kill_switch_tripped: bool = False


def compute_max_open_correlation(
    candidate_symbol: str,
    candidate_side: str,
    open_positions: list[OpenPositionSpec],
    returns_by_symbol: dict[str, pd.Series],
    lookback: int = 72,
) -> tuple[float, float, str | None]:
    """Compute causal trailing return correlation between candidate and open positions.

    Returns: (max_directional_corr, max_abs_corr, most_correlated_symbol)
    Directional correlation accounts for side sign (long+long positive corr stacks risk;
    long+short positive corr hedges risk).
    """
    if not open_positions or candidate_symbol not in returns_by_symbol:
        return 0.0, 0.0, None

    cand_ret = returns_by_symbol[candidate_symbol].dropna().iloc[-lookback:]
    if len(cand_ret) < 20:
        return 0.0, 0.0, None

    cand_sign = 1.0 if candidate_side == "long" else -1.0
    max_dir_corr = 0.0
    max_abs_corr = 0.0
    worst_sym: str | None = None

    for pos in open_positions:
        if pos.symbol not in returns_by_symbol:
            continue
        other_ret = returns_by_symbol[pos.symbol].dropna().iloc[-lookback:]
        aligned = pd.concat([cand_ret, other_ret], axis=1, join="inner").dropna()
        if len(aligned) < 20:
            continue
        a = aligned.iloc[:, 0].to_numpy(dtype=float)
        b = aligned.iloc[:, 1].to_numpy(dtype=float)
        if np.std(a) < 1e-12 or np.std(b) < 1e-12:
            continue
        corr = float(np.corrcoef(a, b)[0, 1])
        if not math.isfinite(corr):
            continue

        pos_sign = 1.0 if pos.side == "long" else -1.0
        dir_corr = cand_sign * pos_sign * corr
        abs_corr = abs(corr)

        if dir_corr > max_dir_corr:
            max_dir_corr = dir_corr
            worst_sym = pos.symbol
        if abs_corr > max_abs_corr:
            max_abs_corr = abs_corr
            if worst_sym is None:
                worst_sym = pos.symbol

    return max_dir_corr, max_abs_corr, worst_sym


class PortfolioRiskEngine:
    """Non-overridable multi-coin portfolio risk gate."""

    def __init__(
        self,
        leverage: int = FUTURES_DEFAULT_LEVERAGE,
        max_open_trades: int = MAX_OPEN_TRADES,
        max_risk_per_trade_pct: float = MAX_RISK_PER_TRADE_PCT,
        max_total_open_risk_pct: float = MAX_TOTAL_OPEN_RISK_PCT,
        max_daily_loss_pct: float = MAX_DAILY_LOSS_PCT,
        max_directional_corr: float = DEFAULT_MAX_CORRELATION,
        max_abs_corr: float = 0.88,
    ) -> None:
        assert_market_config(
            MARKET_TYPE_FUTURES, leverage, FUTURES_REQUIRED_MARGIN_MODE, FUTURES_REQUIRED_POSITION_MODE
        )
        if max_open_trades < 1 or max_open_trades > MAX_OPEN_TRADES:
            raise SafetyViolationError(
                f"max_open_trades={max_open_trades} exceeds hard limit {MAX_OPEN_TRADES}."
            )
        if not (0.0 < max_risk_per_trade_pct <= MAX_RISK_PER_TRADE_PCT):
            raise SafetyViolationError(
                f"max_risk_per_trade_pct={max_risk_per_trade_pct} exceeds hard cap {MAX_RISK_PER_TRADE_PCT}."
            )
        if not (0.0 < max_total_open_risk_pct <= MAX_TOTAL_OPEN_RISK_PCT):
            raise SafetyViolationError(
                f"max_total_open_risk_pct={max_total_open_risk_pct} exceeds hard cap {MAX_TOTAL_OPEN_RISK_PCT}."
            )
        if not (0.0 < max_daily_loss_pct <= MAX_DAILY_LOSS_PCT):
            raise SafetyViolationError(
                f"max_daily_loss_pct={max_daily_loss_pct} exceeds hard cap {MAX_DAILY_LOSS_PCT}."
            )

        self.leverage = leverage
        self.max_open_trades = max_open_trades
        self.max_risk_per_trade_pct = max_risk_per_trade_pct
        self.max_total_open_risk_pct = max_total_open_risk_pct
        self.max_daily_loss_pct = max_daily_loss_pct
        self.max_directional_corr = max_directional_corr
        self.max_abs_corr = max_abs_corr

    def evaluate_candidate(
        self,
        symbol: str,
        side: str,
        entry_price: float,
        stop_loss: float,
        take_profit: float,
        equity: float,
        day_start_equity: float,
        open_positions: list[OpenPositionSpec],
        returns_by_symbol: dict[str, pd.Series] | None = None,
        kill_switch_active: bool = False,
        desired_risk_pct: float = MAX_RISK_PER_TRADE_PCT,
    ) -> PortfolioRiskDecision:
        sym = symbol.upper().strip()
        side_l = side.lower().strip()

        if kill_switch_active:
            return PortfolioRiskDecision(
                approved=False,
                reason="kill_switch_active",
                symbol=sym,
                side=side_l,
                kill_switch_tripped=True,
            )

        if equity <= 0 or day_start_equity <= 0 or entry_price <= 0:
            return PortfolioRiskDecision(
                approved=False, reason="invalid_equity_or_price", symbol=sym, side=side_l
            )

        # 1. 3% UTC daily loss limit
        daily_return = (equity - day_start_equity) / day_start_equity
        if daily_return <= -self.max_daily_loss_pct:
            return PortfolioRiskDecision(
                approved=False,
                reason=f"daily_loss_limit_breached ({daily_return:.2%})",
                symbol=sym,
                side=side_l,
                kill_switch_tripped=True,
            )

        # 2. Max 5 open trades
        if len(open_positions) >= self.max_open_trades:
            return PortfolioRiskDecision(
                approved=False,
                reason=f"max_open_trades_reached ({len(open_positions)}/{self.max_open_trades})",
                symbol=sym,
                side=side_l,
            )

        # 3. Strictly one open trade per coin
        open_same_coin = sum(1 for p in open_positions if p.symbol.upper() == sym)
        if open_same_coin >= MAX_OPEN_TRADES_PER_COIN:
            return PortfolioRiskDecision(
                approved=False,
                reason=f"coin_already_open ({sym})",
                symbol=sym,
                side=side_l,
            )

        # 4. Total open risk <= 3% (NEVER increased for 10 trades); divide existing budget across slots!
        current_open_risk_pct = sum(max(0.0, p.risk_pct) for p in open_positions)
        remaining_risk_pct = self.max_total_open_risk_pct - current_open_risk_pct
        if remaining_risk_pct <= 1e-6:
            return PortfolioRiskDecision(
                approved=False,
                reason=f"total_open_risk_cap_reached ({current_open_risk_pct:.2%}/{self.max_total_open_risk_pct:.2%})",
                symbol=sym,
                side=side_l,
            )

        # Divide total open risk budget evenly when max_open_trades > 3 so up to 10 positions share <=3%.
        slot_budget_pct = self.max_total_open_risk_pct / max(1, self.max_open_trades)
        effective_risk_pct = min(
            desired_risk_pct,
            self.max_risk_per_trade_pct,
            slot_budget_pct if self.max_open_trades > 3 else self.max_risk_per_trade_pct,
            remaining_risk_pct,
        )

        # 4b. Same-direction altcoin cluster cap: prevent 10 same-direction alts acting as one giant bet!
        is_altcoin = sym not in ("BTCUSDT",)
        if is_altcoin:
            same_dir_alts = sum(
                1
                for p in open_positions
                if p.symbol.upper() not in ("BTCUSDT",) and p.side.lower() == side_l
            )
            if same_dir_alts >= MAX_SAME_DIRECTION_ALTCOINS:
                return PortfolioRiskDecision(
                    approved=False,
                    reason=(
                        f"altcoin_directional_cluster_cap_reached "
                        f"({same_dir_alts}/{MAX_SAME_DIRECTION_ALTCOINS} {side_l} altcoins open)"
                    ),
                    symbol=sym,
                    side=side_l,
                )

        # 4c. Total isolated margin cap across all open trades (unchanged budget across up to 10 trades)
        used_margin = sum(
            (abs(p.qty * p.entry_price) / max(1, self.leverage)) for p in open_positions
        )
        sl_dist_est = abs(entry_price - stop_loss)
        est_notional = ((equity * effective_risk_pct) / max(sl_dist_est, 1e-9)) * entry_price
        cand_margin = est_notional / max(1, self.leverage)
        max_margin_budget = equity * MAX_TOTAL_MARGIN_FRACTION
        if used_margin + cand_margin > max_margin_budget + 1e-9:
            return PortfolioRiskDecision(
                approved=False,
                reason=(
                    f"total_margin_cap_reached "
                    f"(${used_margin + cand_margin:.2f} > ${max_margin_budget:.2f})"
                ),
                symbol=sym,
                side=side_l,
            )

        # 5. Correlation cap against open positions
        max_dir_corr, max_abs_corr, corr_sym = compute_max_open_correlation(
            candidate_symbol=sym,
            candidate_side=side_l,
            open_positions=open_positions,
            returns_by_symbol=returns_by_symbol or {},
        )
        if max_dir_corr >= self.max_directional_corr:
            return PortfolioRiskDecision(
                approved=False,
                reason=f"high_directional_correlation ({corr_sym}: {max_dir_corr:.2f} >= {self.max_directional_corr:.2f})",
                symbol=sym,
                side=side_l,
                max_correlation=max_dir_corr,
            )
        if max_abs_corr >= self.max_abs_corr:
            return PortfolioRiskDecision(
                approved=False,
                reason=f"high_abs_correlation ({corr_sym}: {max_abs_corr:.2f} >= {self.max_abs_corr:.2f})",
                symbol=sym,
                side=side_l,
                max_correlation=max_abs_corr,
            )

        # 6. Pre-liquidation stop-loss validation
        try:
            liq_px = assert_stop_before_liquidation(
                side=side_l,
                entry_price=entry_price,
                stop_loss=stop_loss,
                leverage=self.leverage,
            )
        except SafetyViolationError as exc:
            return PortfolioRiskDecision(
                approved=False,
                reason=f"invalid_stop_loss: {exc}",
                symbol=sym,
                side=side_l,
            )

        # 7. Size strictly by risk_amount (leverage never increases dollar risk!)
        # Also cap allocated isolated margin per slot to avoid over-committing account margin across 5 slots.
        risk_amount = equity * effective_risk_pct
        stop_dist = abs(entry_price - stop_loss)
        qty_by_risk = risk_amount / stop_dist

        max_slot_notional = (equity * self.leverage * 0.90) / self.max_open_trades
        qty = min(qty_by_risk, max_slot_notional / entry_price)
        if qty <= 0:
            return PortfolioRiskDecision(
                approved=False, reason="qty_zero", symbol=sym, side=side_l
            )

        actual_risk_amount = qty * stop_dist
        actual_risk_pct = actual_risk_amount / equity

        return PortfolioRiskDecision(
            approved=True,
            reason="approved",
            symbol=sym,
            side=side_l,
            qty=qty,
            risk_pct=actual_risk_pct,
            risk_amount=actual_risk_amount,
            entry_price=entry_price,
            stop_loss=stop_loss,
            take_profit=take_profit,
            liquidation_price=liq_px,
            leverage=self.leverage,
            max_correlation=max_dir_corr,
        )
