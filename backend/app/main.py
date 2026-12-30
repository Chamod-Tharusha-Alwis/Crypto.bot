"""FastAPI application entrypoint."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.dashboard import build_dashboard_router
from app.collector.mql5_bridge import router as mt5_ea_router
from app.config import get_settings
from app.db.session import get_db
from app.safety import (
    ALLOWED_BINANCE_DEMO_HOSTS,
    FUTURES_MAX_LEVERAGE,
    LOCKED_TRADING_MODE,
    MAX_DAILY_LOSS_PCT,
    MAX_RISK_PER_TRADE_PCT,
    REAL_MONEY_ENABLED,
    assert_paper_demo_mode,
)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    settings = get_settings()
    assert_paper_demo_mode(settings.trading_mode)
    yield


def create_app() -> FastAPI:
    app = FastAPI(
        title="BTCUSDT & XAUUSD Algorithmic Trading Platform (DEMO ONLY)",
        version="0.1.0",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "http://localhost:5173",
            "http://127.0.0.1:5173",
        ],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(mt5_ea_router)
    app.include_router(build_dashboard_router(db_dep=get_db))

    @app.get("/health")
    def health() -> dict[str, object]:
        settings = get_settings()
        assert_paper_demo_mode(settings.trading_mode)
        return {
            "status": "ok",
            "mode": LOCKED_TRADING_MODE,
            "real_money_enabled": REAL_MONEY_ENABLED,
            "default_timeframe": settings.default_timeframe,
            "default_market_type": settings.binance_market_type,
            "futures_default_leverage": settings.binance_futures_leverage,
            "futures_max_leverage": FUTURES_MAX_LEVERAGE,
            "margin_mode": settings.binance_futures_margin_mode,
            "position_mode": settings.binance_futures_position_mode,
            "risk_per_trade_pct": MAX_RISK_PER_TRADE_PCT,
            "daily_loss_limit_pct": MAX_DAILY_LOSS_PCT,
            "allowed_binance_demo_hosts": sorted(ALLOWED_BINANCE_DEMO_HOSTS),
            "mt5_bridge_type": "mql5_ea_demo_only",
        }

    return app


app = create_app()
