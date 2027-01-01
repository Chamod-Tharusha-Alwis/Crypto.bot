"""Volatility breakout strategy: Keltner/ATR expansion breakout."""

from __future__ import annotations

import pandas as pd

from app.strategies.base import BaseStrategy


class VolatilityBreakoutStrategy(BaseStrategy):
    name = "volatility_breakout"
    version = "1.0.0"
    category = "volatility"
    description = "Enters when close breaks EMA(20) +/- 2.0 * ATR(14) during volatility expansion."

    def generate_signals(
        self, candles_df: pd.DataFrame, funding_df: pd.DataFrame | None = None
    ) -> pd.Series:
        close = candles_df["close"].astype(float)
        high = candles_df["high"].astype(float)
        low = candles_df["low"].astype(float)
        tr = pd.concat(
            [(high - low), (high - close.shift(1)).abs(), (low - close.shift(1)).abs()],
            axis=1,
        ).max(axis=1)
        atr = tr.rolling(14, min_periods=14).mean()
        mid = close.ewm(span=20, adjust=False).mean()
        sig = pd.Series(0, index=candles_df.index, dtype=int)
        sig[close > mid + 2.0 * atr] = 1
        sig[close < mid - 2.0 * atr] = -1
        return sig
