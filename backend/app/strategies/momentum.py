"""Momentum strategy: 12-bar & 24-bar ROC alignment with above-average volume."""

from __future__ import annotations

import pandas as pd

from app.strategies.base import BaseStrategy


class MomentumStrategy(BaseStrategy):
    name = "momentum"
    version = "1.0.0"
    category = "momentum"
    description = "Dual-horizon 12/24-bar rate-of-change momentum confirmed by volume > 20-bar avg."

    def generate_signals(
        self, candles_df: pd.DataFrame, funding_df: pd.DataFrame | None = None
    ) -> pd.Series:
        close = candles_df["close"].astype(float)
        vol = candles_df["volume"].astype(float)
        roc12 = close.pct_change(12)
        roc24 = close.pct_change(24)
        vol_ok = vol > vol.rolling(20, min_periods=10).mean()
        sig = pd.Series(0, index=candles_df.index, dtype=int)
        sig[(roc12 > 0.01) & (roc24 > 0.015) & vol_ok] = 1
        sig[(roc12 < -0.01) & (roc24 < -0.015) & vol_ok] = -1
        return sig
