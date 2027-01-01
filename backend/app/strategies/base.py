"""Common Strategy interface & one-file auto-discovery registry.

Adding a new strategy requires ONLY creating ONE Python module under `app/strategies/`
that defines a subclass of `BaseStrategy`.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
import importlib
import pkgutil
from typing import Any

import pandas as pd


@dataclass(frozen=True)
class StrategySignal:
    direction: str  # "long" | "short" | "flat"
    confidence: float  # 0.5..1.0
    reason: str
    strategy_name: str
    strategy_version: str


class BaseStrategy(ABC):
    name: str = "base"
    version: str = "1.0.0"
    category: str = "general"
    description: str = ""

    @abstractmethod
    def generate_signals(
        self, candles_df: pd.DataFrame, funding_df: pd.DataFrame | None = None
    ) -> pd.Series:
        """Return causal integer signal Series (-1 short, 0 flat, +1 long) indexed like candles_df."""

    def explain_latest(
        self, candles_df: pd.DataFrame, funding_df: pd.DataFrame | None = None
    ) -> StrategySignal:
        sigs = self.generate_signals(candles_df, funding_df=funding_df)
        if sigs.empty:
            return StrategySignal("flat", 0.5, "No candle data", self.name, self.version)
        val = int(sigs.iloc[-1])
        if val > 0:
            return StrategySignal("long", 0.62, f"{self.name}: bullish setup", self.name, self.version)
        if val < 0:
            return StrategySignal("short", 0.62, f"{self.name}: bearish setup", self.name, self.version)
        return StrategySignal("flat", 0.50, f"{self.name}: neutral", self.name, self.version)

    def metadata(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "category": self.category,
            "description": self.description,
        }


def discover_strategies() -> dict[str, BaseStrategy]:
    """Auto-discover every BaseStrategy subclass inside app.strategies (one file = one strategy)."""
    import app.strategies as pkg

    found: dict[str, BaseStrategy] = {}
    for _finder, mod_name, is_pkg in pkgutil.iter_modules(pkg.__path__):
        if is_pkg or mod_name in ("base", "lab", "__init__"):
            continue
        mod = importlib.import_module(f"app.strategies.{mod_name}")
        for attr in vars(mod).values():
            if (
                isinstance(attr, type)
                and issubclass(attr, BaseStrategy)
                and attr is not BaseStrategy
            ):
                inst = attr()
                found[inst.name] = inst
    return dict(sorted(found.items()))
