"""LightGBM strategy wrapper conforming to BaseStrategy interface."""

from __future__ import annotations

import numpy as np
import pandas as pd

from app.indicators.engine import FEATURE_COLUMNS, compute_indicators
from app.ml.dataset import build_supervised_dataset, probabilities_to_signals
from app.ml.walk_forward import train_lightgbm_classifier
from app.safety import MARKET_TYPE_FUTURES
from app.strategies.base import BaseStrategy


class LightGbmStrategy(BaseStrategy):
    name = "lgbm_model"
    version = "2.0.0"
    category = "ml"
    description = "Causal purged LightGBM classifier trained strictly on prior bars."

    def generate_signals(
        self, candles_df: pd.DataFrame, funding_df: pd.DataFrame | None = None
    ) -> pd.Series:
        sig = pd.Series(0, index=candles_df.index, dtype=int)
        if len(candles_df) < 160:
            return sig
        ds = build_supervised_dataset(candles_df, horizon=4)
        if len(ds) < 100:
            return sig
        split_i = max(80, int(len(ds) * 0.6))
        train_end = split_i - 5  # strict purge gap >= horizon + 1
        if train_end < 60:
            return sig
        tr = ds.iloc[:train_end]
        if tr["target"].nunique() < 2:
            return sig
        model = train_lightgbm_classifier(tr, tr["target"], random_state=42)
        ind = compute_indicators(candles_df)
        valid_rows = ind.dropna(subset=list(FEATURE_COLUMNS))
        oos_start_time = ds.iloc[split_i]["open_time"]
        oos_rows = valid_rows[valid_rows["open_time"] >= oos_start_time]
        if oos_rows.empty:
            return sig
        probs = model.predict(oos_rows[list(FEATURE_COLUMNS)])
        oos_sigs = probabilities_to_signals(probs, market_type=MARKET_TYPE_FUTURES, threshold=0.56)
        sig.loc[oos_rows.index] = np.asarray(oos_sigs, dtype=int)
        return sig
