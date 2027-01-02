"""FastAPI application entrypoint with JWT auth, observability, and weekly scheduler."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
import os

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.auth import build_auth_router, ensure_admin_user, require_current_user
from app.api.dashboard import build_dashboard_router
from app.collector.mql5_bridge import router as mt5_ea_router
from app.config import get_settings
from app.db.session import get_db, get_session_factory
from app.observability.alerts import dispatch_alert
from app.observability.logging import record_system_log, redact_text
from app.retraining.scheduler import create_weekly_scheduler, set_active_scheduler
from app.runtime.supervisor import DemoTradingSupervisor
from app.safety import (
    ALLOWED_BINANCE_DEMO_HOSTS,
    FUTURES_MAX_LEVERAGE,
    LOCKED_TRADING_MODE,
    MARKET_TYPE_FUTURES,
    MAX_DAILY_LOSS_PCT,
    MAX_RISK_PER_TRADE_PCT,
    REAL_MONEY_ENABLED,
    assert_paper_demo_mode,
)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    settings = get_settings()
    assert_paper_demo_mode(settings.trading_mode)

    # Seed admin user if ADMIN_PASSWORD is provided in .env, and demote any active model
    # failing the stricter real-Binance 90-day OOS gate back to AI signal-only.
    if os.environ.get("DISABLE_STARTUP_DB_SEED") != "1":
        try:
            from app.retraining.service import demote_invalid_active_models

            with get_session_factory()() as session:
                ensure_admin_user(session)
                demote_invalid_active_models(session)
        except Exception:
            pass

    # Record process boot & detect unexpected crashes/OOM kills vs clean deploys
    if os.environ.get("DISABLE_STARTUP_DB_SEED") != "1" and not os.environ.get("PYTEST_CURRENT_TEST"):
        try:
            from app.runtime.lifecycle import record_app_startup

            with get_session_factory()() as session:
                record_app_startup(session)
        except Exception:
            pass

    # Reconcile open DB trades vs demo exchange positions & active stop-losses on startup.
    if os.environ.get("DISABLE_STARTUP_RECONCILE") != "1":
        try:
            with get_session_factory()() as session:
                DemoTradingSupervisor().startup_reconcile(
                    session=session, market_type=MARKET_TYPE_FUTURES
                )
        except Exception:
            pass
        # Run startup system health preflight (blocks new entries if critical check fails)
        try:
            from app.runtime.preflight import run_system_preflight

            with get_session_factory()() as session:
                run_system_preflight(session, notify_on_critical=True)
        except Exception:
            pass

    scheduler = None
    if os.environ.get("DISABLE_SCHEDULER") != "1":
        scheduler = create_weekly_scheduler()
        scheduler.start()
        set_active_scheduler(scheduler)

    # Start Binance Demo Futures User Data Stream (ALGO_UPDATE, ORDER_TRADE_UPDATE, ACCOUNT_UPDATE)
    if (
        os.environ.get("DISABLE_USER_STREAM") != "1"
        and os.environ.get("DISABLE_SCHEDULER") != "1"
        and not os.environ.get("PYTEST_CURRENT_TEST")
    ):
        try:
            from app.runtime.user_stream import start_global_user_stream

            start_global_user_stream()
        except Exception as exc:
            record_system_log(
                None, "ERROR", "user_stream", f"Failed to start User Data Stream: {redact_text(str(exc))}"
            )
    try:
        yield
    finally:
        try:
            if os.environ.get("DISABLE_STARTUP_DB_SEED") != "1" and not os.environ.get("PYTEST_CURRENT_TEST"):
                from app.runtime.lifecycle import record_app_clean_shutdown

                with get_session_factory()() as session:
                    record_app_clean_shutdown(session)
        except Exception:
            pass
        try:
            from app.runtime.user_stream import stop_global_user_stream

            stop_global_user_stream()
        except Exception:
            pass
        set_active_scheduler(None)
        if scheduler is not None:
            scheduler.shutdown(wait=False)


def create_app() -> FastAPI:
    app = FastAPI(
        title="BTCUSDT & XAUUSD Algorithmic Trading Platform (DEMO ONLY)",
        version="0.1.0",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=get_settings().cors_origin_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-MT5-Bridge-Token", "X-CSRF-Token"],
    )

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        response.headers.setdefault(
            "Content-Security-Policy",
            (
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; connect-src 'self' wss://demo-fstream.binance.com "
                "wss://fstream.binancefuture.com "
                "wss://stream.binance.com:9443 wss://data-stream.binance.vision "
                "https://demo-fapi.binance.com https://demo-api.binance.com; "
                "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
            ),
        )
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        msg = redact_text(f"Unhandled error on {request.method} {request.url.path}: {exc}")
        try:
            with get_session_factory()() as session:
                record_system_log(session, "ERROR", "fastapi", msg)
                dispatch_alert(session, "CRITICAL", "unhandled_error", msg)
        except Exception:
            record_system_log(None, "ERROR", "fastapi", msg)
        return JSONResponse(status_code=500, content={"detail": "Internal server error."})

    app.include_router(mt5_ea_router)
    app.include_router(build_auth_router(db_dep=get_db))
    app.include_router(build_dashboard_router(db_dep=get_db, auth_dep=require_current_user))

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
