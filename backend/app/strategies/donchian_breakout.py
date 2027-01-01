"""Trend strategy: 20-bar Donchian channel breakout."""

from __future__ import annotations

import pandas as pd

from app.strategies.base import BaseStrategy


class DonchianBreakoutStrategy(BaseStrategy):
    name = "donchian_breakout"
    version = "1.0.0"
    category = "trend"
    description = "20-bar Donchian high/low breakout using strictly prior-bar channel levels."

    def generate_signals(
        self, candles_df: pd.DataFrame, funding_df: pd.DataFrame | None = None
    ) -> pd.Series:
        close = candles_df["close"].astype(float)
        high_20 = candles_df["high"].astype(float).rolling(20, min_periods=20).max().shift(1)
        low_20 = candles_df["low"].astype(float).rolling(20, min_periods=20).min().shift(1)
        sig = pd.Series(0, index=candles_df.index, dtype=int)
        sig[close > high_20] = 1
        sig[close < low_20] = -1
        return sig
