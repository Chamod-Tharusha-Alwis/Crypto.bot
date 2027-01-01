"""Phase 9 tests: Multi-user demo accounts, registration + email verification + admin approval,
password reset session revocation, TOTP 2FA, Fernet-encrypted demo keys (never returned raw,
withdrawal keys rejected), strict cross-user IDOR isolation, Admin Global Kill Switch, audit log,
and account deletion."""

from __future__ import annotations

from fastapi.testclient import TestClient
import pyotp
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.auth import reset_login_rate_limiter
from app.config import get_settings
from app.db.models import Trade, User, UserExchangeKey
from app.main import create_app
from app.safety import MARKET_TYPE_FUTURES


def _register_verify_approve_and_login(
    client: TestClient, admin_hdr: dict[str, str], username: str, email: str, password: str
) -> tuple[int, dict[str, str]]:
    r_reg = client.post(
        "/api/auth/register",
        json={
            "username": username,
            "email": email,
            "password": password,
            "terms_accepted": True,
        },
    )
    assert r_reg.status_code == 200
    uid = r_reg.json()["id"]
    vtok = r_reg.json()["verification_token_preview"]
    assert vtok

    # Login blocked before email verification & approval
    r_block1 = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r_block1.status_code == 403

    # Verify email
    r_ver = client.post("/api/auth/verify-email", json={"username": username, "token": vtok})
    assert r_ver.status_code == 200

    # Still blocked until admin approves!
    r_block2 = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r_block2.status_code == 403

    # Admin approves
    r_app = client.post(
        f"/api/admin/users/{uid}/approve", headers=admin_hdr, json={"approved": True}
    )
    assert r_app.status_code == 200

    # Now login succeeds!
    r_login = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r_login.status_code == 200
    return uid, {"Authorization": f"Bearer {r_login.json()['access_token']}"}


def test_multiuser_isolation_encrypted_demo_keys_2fa_global_kill_and_deletion(
    migrated_db, monkeypatch
) -> None:
    # Disable Resend inside test so no external emails are sent and dev token previews are returned.
    monkeypatch.setenv("RESEND_API_KEY", "")
    get_settings.cache_clear()
    reset_login_rate_limiter()
    app = create_app()
    client = TestClient(app)
    s = get_settings()

    admin_tok = client.post(
        "/api/auth/login", json={"username": s.admin_username, "password": s.admin_password}
    ).json()["access_token"]
    admin_hdr = {"Authorization": f"Bearer {admin_tok}"}

    # 1. Terms acceptance required on registration
    r_noterms = client.post(
        "/api/auth/register",
        json={
            "username": "no_terms",
            "email": "noterms@example.com",
            "password": "StrongPassword123!",
            "terms_accepted": False,
        },
    )
    assert r_noterms.status_code == 400

    # 2. Register, verify, approve, and login User A and User B
    uid_a, hdr_a = _register_verify_approve_and_login(
        client, admin_hdr, "alice_demo", "alice@example.com", "AliceStrongPass123!"
    )
    uid_b, hdr_b = _register_verify_approve_and_login(
        client, admin_hdr, "bob_demo", "bob@example.com", "BobStrongPass123!"
    )

    # 3. Non-admin cannot access admin endpoints (403)
    assert client.get("/api/admin/users", headers=hdr_a).status_code == 403
    assert (
        client.post("/api/admin/global-kill-switch", headers=hdr_a, json={"reason": "hack"}).status_code
        == 403
    )

    # 4. Encrypted demo keys: withdrawal key REJECTED; safe demo key stored encrypted & NEVER returned raw
    r_bad_key = client.put(
        "/api/account/demo-keys",
        headers=hdr_a,
        json={
            "exchange_name": "binance_demo",
            "api_key": "demo_key_withdraw_123456",
            "api_secret": "demo_secret_withdraw_123456",
            "permissions_override": {"enableWithdrawals": True},
        },
    )
    assert r_bad_key.status_code == 400
    assert "withdrawal" in r_bad_key.json()["detail"].lower()

    r_ok_key = client.put(
        "/api/account/demo-keys",
        headers=hdr_a,
        json={
            "exchange_name": "binance_demo",
            "api_key": "alice_demo_key_9988",
            "api_secret": "alice_demo_secret_7766",
            "permissions_override": {"enableWithdrawals": False},
        },
    )
    assert r_ok_key.status_code == 200
    body_k = r_ok_key.json()
    assert body_k["connected"] is True
    assert body_k["key_last4"] == "9988"
    assert "alice_demo_key_9988" not in str(body_k)
    assert "alice_demo_secret_7766" not in str(body_k)

    # Verify DB stores ciphertext (not plaintext!)
    with Session(migrated_db) as sess:
        key_row = sess.scalar(select(UserExchangeKey).where(UserExchangeKey.user_id == uid_a))
        assert key_row is not None
        assert "alice_demo_key_9988" not in key_row.api_key_encrypted
        assert "alice_demo_secret_7766" not in key_row.api_secret_encrypted

    # User B sees connected=False (cannot see Alice's keys!)
    assert client.get("/api/account/demo-keys", headers=hdr_b).json()["connected"] is False

    # 5. Strict cross-user IDOR isolation on trades, profit reports, and signals
    with Session(migrated_db) as sess:
        sess.add(
            Trade(
                symbol="BTCUSDT",
                broker="binance_demo_usdtm_futures",
                market_type=MARKET_TYPE_FUTURES,
                leverage=2,
                margin_mode="isolated",
                side="long",
                qty=0.01,
                entry_price=50_000.0,
                exit_price=51_000.0,
                stop_loss=49_000.0,
                pnl=10.0,
                status="closed",
                reason="take_profit_hit",
                owner_user_id=uid_a,
            )
        )
        sess.add(
            Trade(
                symbol="ETHUSDT",
                broker="binance_demo_usdtm_futures",
                market_type=MARKET_TYPE_FUTURES,
                leverage=2,
                margin_mode="isolated",
                side="short",
                qty=0.1,
                entry_price=3_000.0,
                exit_price=3_100.0,
                stop_loss=3_100.0,
                pnl=-10.0,
                status="closed",
                reason="stop_loss_hit",
                owner_user_id=uid_b,
            )
        )
        sess.commit()

    ov_a = client.get("/api/dashboard/overview", headers=hdr_a).json()
    ov_b = client.get("/api/dashboard/overview", headers=hdr_b).json()
    assert [t["symbol"] for t in ov_a["trades"]] == ["BTCUSDT"]
    assert [t["symbol"] for t in ov_b["trades"]] == ["ETHUSDT"]

    rep_a = client.get("/api/reports/profit?range=30d", headers=hdr_a).json()
    rep_b = client.get("/api/reports/profit?range=30d", headers=hdr_b).json()
    assert rep_a["summary"]["net_profit_usdt"] == 10.0
    assert rep_b["summary"]["net_profit_usdt"] == -10.0

    # Alice creates a signal; Bob CANNOT see it or close it!
    sig_a = client.post(
        "/api/signals/parse-and-track",
        headers=hdr_a,
        json={
            "source": "AlicePrivate",
            "raw_text": "LONG SOLUSDT Entry 150 SL 145 TP1 160 2x",
            "reference_price": 150.0,
        },
    ).json()
    assert len(client.get("/api/signals", headers=hdr_b).json()["signals"]) == 0
    assert (
        client.post(
            f"/api/signals/{sig_a['id']}/close-paper", headers=hdr_b, json={"exit_price": 160.0}
        ).status_code
        == 403
    )

    # 6. Per-user Kill Switch does NOT affect Bob; Admin Global Kill Switch halts BOTH!
    assert (
        client.post("/api/account/kill-switch", headers=hdr_a, json={"reason": "alice_stop"}).status_code
        == 200
    )
    assert client.get("/api/auth/me", headers=hdr_a).json()["kill_switch_triggered"] is True
    assert client.get("/api/auth/me", headers=hdr_b).json()["kill_switch_triggered"] is False

    r_glob = client.post(
        "/api/admin/global-kill-switch", headers=admin_hdr, json={"reason": "emergency_maintenance"}
    )
    assert r_glob.status_code == 200
    assert client.get("/api/auth/me", headers=hdr_b).json()["kill_switch_triggered"] is True

    # 7. TOTP 2FA setup, enable, and login enforcement
    r_2fa = client.post("/api/auth/2fa/setup", headers=hdr_a)
    assert r_2fa.status_code == 200
    secret = r_2fa.json()["secret"]
    code = pyotp.TOTP(secret).now()
    assert client.post("/api/auth/2fa/enable", headers=hdr_a, json={"code": code}).status_code == 200

    # Login without TOTP now fails; login with valid TOTP succeeds
    assert (
        client.post(
            "/api/auth/login", json={"username": "alice_demo", "password": "AliceStrongPass123!"}
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/auth/login",
            json={
                "username": "alice_demo",
                "password": "AliceStrongPass123!",
                "totp_code": pyotp.TOTP(secret).now(),
            },
        ).status_code
        == 200
    )

    # 8. Password reset invalidates old token immediately via token_version bump
    r_pr = client.post("/api/auth/password-reset/request", json={"email": "bob@example.com"})
    rtok = r_pr.json()["reset_token_preview"]
    assert (
        client.post(
            "/api/auth/password-reset/confirm",
            json={"email": "bob@example.com", "token": rtok, "new_password": "BobNewStrongPass999!"},
        ).status_code
        == 200
    )
    # Bob's old JWT is now rejected!
    assert client.get("/api/auth/me", headers=hdr_b).status_code == 401

    # 9. Audit logs scoped per user + Account Deletion purges keys & revokes access
    logs_a = client.get("/api/audit-logs", headers=hdr_a).json()["logs"]
    assert all(l["user_id"] == uid_a for l in logs_a)

    r_del = client.request(
        "DELETE",
        "/api/account/me",
        headers=hdr_a,
        json={"password": "AliceStrongPass123!", "confirm_phrase": "DELETE MY ACCOUNT"},
    )
    assert r_del.status_code == 200
    assert r_del.json()["keys_purged"] == 1
    assert client.get("/api/auth/me", headers=hdr_a).status_code == 401
