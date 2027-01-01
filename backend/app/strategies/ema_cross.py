"""Trend strategy: EMA 20/50 crossover with minimum spread filter."""

from __future__ import annotations

import pandas as pd

from app.strategies.base import BaseStrategy


class EmaCrossStrategy(BaseStrategy):
    name = "ema_cross"
    version = "1.0.0"
    category = "trend"
    description = "EMA 20 / EMA 50 directional trend crossover with 0.15% deadband."

    def generate_signals(
        self, candles_df: pd.DataFrame, funding_df: pd.DataFrame | None = None
    ) -> pd.Series:
        close = candles_df["close"].astype(float)
        ema_fast = close.ewm(span=20, adjust=False).mean()
        ema_slow = close.ewm(span=50, adjust=False).mean()
        spread = (ema_fast - ema_slow) / ema_slow.replace(0.0, pd.NA)
        sig = pd.Series(0, index=candles_df.index, dtype=int)
        sig[spread > 0.0015] = 1
        sig[spread < -0.0015] = -1
        return sig
