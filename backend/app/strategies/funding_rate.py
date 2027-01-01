"""Funding-rate strategy: contrarian carry fading crowded extreme 8h funding."""

from __future__ import annotations

import pandas as pd

from app.strategies.base import BaseStrategy


class FundingRateStrategy(BaseStrategy):
    name = "funding_rate"
    version = "1.0.0"
    category = "carry"
    description = "Fades overcrowded perpetual positioning when 8h funding exceeds +/-0.05%."

    def generate_signals(
        self, candles_df: pd.DataFrame, funding_df: pd.DataFrame | None = None
    ) -> pd.Series:
        sig = pd.Series(0, index=candles_df.index, dtype=int)
        if funding_df is None or funding_df.empty or "funding_rate" not in funding_df.columns:
            return sig
        c_times = pd.DataFrame({"open_time": pd.to_datetime(candles_df["open_time"], utc=True)})
        f_df = funding_df.copy()
        f_df["funding_time"] = pd.to_datetime(f_df["funding_time"], utc=True)
        f_df = f_df.sort_values("funding_time")
        merged = pd.merge_asof(
            c_times.sort_values("open_time"),
            f_df[["funding_time", "funding_rate"]],
            left_on="open_time",
            right_on="funding_time",
            direction="backward",
        )
        fr = merged["funding_rate"].fillna(0.0).to_numpy()
        sig_vals = pd.Series(0, index=candles_df.index, dtype=int)
        sig_vals[fr >= 0.0005] = -1  # crowded longs -> short carry
        sig_vals[fr <= -0.0005] = 1  # crowded shorts -> long carry
        return sig_vals
