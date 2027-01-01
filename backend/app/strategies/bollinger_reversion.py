"""Mean reversion strategy: Bollinger Bands (20, 2.0 sigma) fade."""

from __future__ import annotations

import pandas as pd

from app.strategies.base import BaseStrategy


class BollingerReversionStrategy(BaseStrategy):
    name = "bollinger_reversion"
    version = "1.0.0"
    category = "mean_reversion"
    description = "Mean reversion when price closes outside 20-bar 2-sigma Bollinger Bands."

    def generate_signals(
        self, candles_df: pd.DataFrame, funding_df: pd.DataFrame | None = None
    ) -> pd.Series:
        close = candles_df["close"].astype(float)
        ma = close.rolling(20, min_periods=20).mean()
        sd = close.rolling(20, min_periods=20).std(ddof=0)
        upper = ma + 2.0 * sd
        lower = ma - 2.0 * sd
        sig = pd.Series(0, index=candles_df.index, dtype=int)
        sig[close < lower] = 1
        sig[close > upper] = -1
        return sig
