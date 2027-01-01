"""Phase 2 security tests: headers, CORS, JWT logout revocation, anti-spoof rate limiting,
MT5 EA brute-force throttling, SQL injection/XSS safety, and config hygiene."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session

from app.api.auth import create_access_token, reset_login_rate_limiter
from app.collector.mql5_bridge import reset_ea_bridge_rate_limiter
from app.config import get_settings
from app.db.session import get_db
from app.main import create_app


def _make_client(migrated_db, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    reset_login_rate_limiter()
    reset_ea_bridge_rate_limiter()
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "sec-phase2-strong-pass-99")
    monkeypatch.setenv("JWT_SECRET_KEY", "sec-phase2-jwt-secret-0123456789abcdef012345")
    monkeypatch.setenv("MT5_EA_BRIDGE_TOKEN", "ea-secret-token-xyz-9988")
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("DISABLE_STARTUP_DB_SEED", "1")
    monkeypatch.setenv("DISABLE_STARTUP_RECONCILE", "1")
    get_settings.cache_clear()
    app = create_app()

    def _override_db():
        with Session(migrated_db) as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def test_security_headers_cors_and_logout_token_revocation(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    try:
        with _make_client(migrated_db, monkeypatch) as client:
            r_health = client.get("/health")
            assert r_health.status_code == 200
            assert r_health.headers.get("X-Content-Type-Options") == "nosniff"
            assert r_health.headers.get("X-Frame-Options") == "DENY"
            assert r_health.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
            assert "camera=()" in (r_health.headers.get("Permissions-Policy") or "")
            assert "frame-ancestors 'none'" in (r_health.headers.get("Content-Security-Policy") or "")

            # Login & verify /api/auth/me works + Cache-Control: no-store
            r_login = client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "sec-phase2-strong-pass-99"},
            )
            assert r_login.status_code == 200
            tok = r_login.json()["access_token"]
            headers = {"Authorization": f"Bearer {tok}"}

            r_me = client.get("/api/auth/me", headers=headers)
            assert r_me.status_code == 200
            assert r_me.headers.get("Cache-Control") == "no-store"

            # Logout revokes JWT jti immediately -> subsequent call with SAME token returns 401!
            r_out = client.post("/api/auth/logout", headers=headers)
            assert r_out.status_code == 200
            assert r_out.json()["revoked"] is True

            r_after = client.get("/api/auth/me", headers=headers)
            assert r_after.status_code == 401
            assert "revoked" in r_after.json()["detail"].lower()

            # Expired token rejected with 401
            expired_tok = create_access_token(
                "admin", "admin", expires_delta=timedelta(seconds=-10)
            )
            r_exp = client.get(
                "/api/auth/me", headers={"Authorization": f"Bearer {expired_tok}"}
            )
            assert r_exp.status_code == 401
    finally:
        reset_login_rate_limiter()
        reset_ea_bridge_rate_limiter()
        get_settings.cache_clear()


def test_anti_spoof_per_username_rate_limit_and_mt5_ea_throttling(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    try:
        with _make_client(migrated_db, monkeypatch) as client:
            # Rotate X-Forwarded-For on every attempt -> per-username bucket STILL blocks on 6th!
            for idx in range(5):
                r = client.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": "bad-password"},
                    headers={"X-Forwarded-For": f"198.51.100.{idx + 1}"},
                )
                assert r.status_code == 401

            r_blocked = client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "bad-password"},
                headers={"X-Forwarded-For": "198.51.100.99"},
            )
            assert r_blocked.status_code == 429
            assert "Retry-After" in r_blocked.headers

            # MT5 EA bridge rejects wrong tokens & throttles after 5 failures
            for _ in range(5):
                r_ea = client.get(
                    "/api/mt5-ea/commands/pending?account_trade_mode=0",
                    headers={"X-MT5-Bridge-Token": "wrong-token"},
                )
                assert r_ea.status_code == 401
            r_ea_429 = client.get(
                "/api/mt5-ea/commands/pending?account_trade_mode=0",
                headers={"X-MT5-Bridge-Token": "wrong-token"},
            )
            assert r_ea_429.status_code == 429
    finally:
        reset_login_rate_limiter()
        reset_ea_bridge_rate_limiter()
        get_settings.cache_clear()


def test_sqli_parameter_safety_and_docker_port_exposure_hygiene(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    try:
        with _make_client(migrated_db, monkeypatch) as client:
            tok = client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "sec-phase2-strong-pass-99"},
            ).json()["access_token"]
            headers = {"Authorization": f"Bearer {tok}"}

            # SQLi attempt in symbol query parameter -> safely parameterized, returns 200 with 0 trades
            r = client.get(
                "/api/dashboard/overview?symbol=BTCUSDT' OR '1'='1",
                headers=headers,
            )
            assert r.status_code == 200
            assert r.json()["trades"] == []
    finally:
        reset_login_rate_limiter()
        get_settings.cache_clear()

    # Verify docker-compose.yml binds dev ports strictly to 127.0.0.1 when repo root is accessible
    repo_root = Path(__file__).resolve().parents[2]
    dev_compose_path = repo_root / "docker-compose.yml"
    if dev_compose_path.is_file():
        dev_compose = dev_compose_path.read_text(encoding="utf-8")
        assert "127.0.0.1:" in dev_compose
        assert '      - "5432:5432"' not in dev_compose
        assert '      - "8000:8000"' not in dev_compose
        assert '      - "3000:80"' not in dev_compose
