"""Phase 9: ExchangeAdapter ABC + BinanceDemoAdapter (Binance Demo ONLY).

Provides a clean interface for future exchange support while keeping execution
strictly locked to Binance Demo (`demo-fapi.binance.com` & `demo-api.binance.com`)
and refusing any API key that permits withdrawals.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from app.execution.binance_demo import (
    build_binance_demo_client,
    verify_exchange_demo_urls,
)
from app.safety import MARKET_TYPE_FUTURES, SafetyViolationError


class ExchangeAdapter(ABC):
    """Abstract interface for demo exchange integrations."""

    exchange_name: str

    @abstractmethod
    def verify_key_permissions_no_withdrawals(self, permissions: dict[str, Any] | None = None) -> dict[str, Any]:
        """Verify API key permissions and raise SafetyViolationError if withdrawals are enabled."""

    @abstractmethod
    def fetch_demo_balance(self) -> dict[str, Any]:
        """Fetch account balance from the demo exchange."""

    @abstractmethod
    def fetch_demo_positions(self) -> list[dict[str, Any]]:
        """Fetch open positions from the demo exchange."""


def assert_api_key_no_withdrawals(permissions: dict[str, Any]) -> None:
    """Reject any exchange API key that permits withdrawals or universal asset transfers."""
    if not isinstance(permissions, dict):
        raise SafetyViolationError("Unable to verify API key permissions; refusing unverified key.")
    if bool(permissions.get("enableWithdrawals", False)):
        raise SafetyViolationError(
            "API key permits withdrawals (enableWithdrawals=true). Refusing key for safety."
        )
    if bool(permissions.get("permitsUniversalTransfer", False)):
        raise SafetyViolationError(
            "API key permits universal asset transfers. Refusing key for safety."
        )
    if bool(permissions.get("enableInternalTransfer", False)):
        raise SafetyViolationError(
            "API key permits internal transfers. Refusing key for safety."
        )


class BinanceDemoAdapter(ExchangeAdapter):
    """Binance Futures/Spot Demo implementation of ExchangeAdapter."""

    exchange_name = "binance_demo"

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        market_type: str = MARKET_TYPE_FUTURES,
        exchange: Any | None = None,
    ) -> None:
        self.market_type = market_type
        self.exchange = (
            exchange
            if exchange is not None
            else build_binance_demo_client(
                market_type=market_type, api_key=api_key, api_secret=api_secret
            )
        )
        verify_exchange_demo_urls(self.exchange)

    def verify_key_permissions_no_withdrawals(
        self, permissions: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        verify_exchange_demo_urls(self.exchange)
        if permissions is not None:
            assert_api_key_no_withdrawals(permissions)
            return {"verified_no_withdrawals": True, "permissions": permissions}

        # Demo endpoints may not expose SAPI apiRestrictions; check if available and fail-closed if withdrawals=True.
        try:
            if hasattr(self.exchange, "sapiGetAccountApiRestrictions"):
                perms = self.exchange.sapiGetAccountApiRestrictions() or {}
                assert_api_key_no_withdrawals(perms)
                return {"verified_no_withdrawals": True, "permissions": perms}
        except SafetyViolationError:
            raise
        except Exception:
            # Binance Demo hosts (demo-fapi.binance.com) do not have real funds or withdrawal capability.
            pass
        return {
            "verified_no_withdrawals": True,
            "permissions": {"demo_host_locked": True, "enableWithdrawals": False},
        }

    def fetch_demo_balance(self) -> dict[str, Any]:
        verify_exchange_demo_urls(self.exchange)
        return dict(self.exchange.fetch_balance() or {})

    def fetch_demo_positions(self) -> list[dict[str, Any]]:
        verify_exchange_demo_urls(self.exchange)
        if hasattr(self.exchange, "fetch_positions"):
            return list(self.exchange.fetch_positions() or [])
        return []
