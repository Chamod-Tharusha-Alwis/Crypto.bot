"""Mean reversion strategy: RSI 14 oversold/overbought reversal."""

from __future__ import annotations

import pandas as pd

from app.strategies.base import BaseStrategy


class RsiMeanReversionStrategy(BaseStrategy):
    name = "rsi_mean_reversion"
    version = "1.0.0"
    category = "mean_reversion"
    description = "Fades extreme RSI(14) < 30 (long) and > 70 (short)."

    def generate_signals(
        self, candles_df: pd.DataFrame, funding_df: pd.DataFrame | None = None
    ) -> pd.Series:
        close = candles_df["close"].astype(float)
        delta = close.diff()
        gain = delta.clip(lower=0.0).ewm(alpha=1 / 14, adjust=False).mean()
        loss = (-delta.clip(upper=0.0)).ewm(alpha=1 / 14, adjust=False).mean()
        rs = gain / loss.replace(0.0, pd.NA)
        rsi = 100.0 - (100.0 / (1.0 + rs))
        sig = pd.Series(0, index=candles_df.index, dtype=int)
        sig[rsi < 30.0] = 1
        sig[rsi > 70.0] = -1
        return sig
