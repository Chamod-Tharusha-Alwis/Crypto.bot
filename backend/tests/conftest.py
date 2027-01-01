"""Shared pytest fixtures for PostgreSQL (TEST_DATABASE_URL) or SQLite fallback."""

from __future__ import annotations

import os
from pathlib import Path

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import text

from app.db.base import Base
from app.db.session import build_engine
from app.runtime.preflight import set_last_preflight_report
from app.runtime.sl_watchdog import set_last_sl_watchdog_report


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "live_binance: calls real demo-fapi.binance.com (geo-blocked with HTTP 451 on US CI runners)"
    )


def pytest_collection_modifyitems(config, items):
    # ponytail: env flag, not auto-detect. Set SKIP_LIVE_BINANCE=1 only where Binance is unreachable (GitHub CI).
    if os.environ.get("SKIP_LIVE_BINANCE") != "1":
        return
    skip = pytest.mark.skip(reason="SKIP_LIVE_BINANCE=1: Binance blocks this runner region (HTTP 451)")
    for item in items:
        if "live_binance" in item.keywords:
            item.add_marker(skip)


@pytest.fixture()
def migrated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Prevent FastAPI lifespan startup_reconcile from touching or importing live Binance Demo positions during isolated DB tests!
    monkeypatch.setenv("DISABLE_STARTUP_RECONCILE", "1")
    # Clear module-level runtime caches so simulated failures in one test never leak into the next test.
    set_last_preflight_report(None)
    set_last_sl_watchdog_report(None)
    db_url = os.environ.get("TEST_DATABASE_URL")
    if not db_url:
        db_url = f"sqlite:///{(tmp_path / 'test.sqlite').as_posix()}"

    backend_dir = Path(__file__).resolve().parents[1]
    alembic_cfg = Config(str(backend_dir / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    alembic_cfg.set_main_option("sqlalchemy.url", db_url)

    command.upgrade(alembic_cfg, "head")

    engine = build_engine(db_url)
    # Clean all rows before each test while keeping schema migrated at head.
    with engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(table.delete())
    try:
        yield engine
    finally:
        engine.dispose()
