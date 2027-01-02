"""Module 8 + Phase 9: Multi-user Argon2 auth, JWT revocation + token_version, sliding-window rate limits,
registration with admin approval, email verification, password reset, TOTP 2FA, encrypted per-user demo keys,
per-user & admin global Kill Switch, audit logs, and account deletion."""

from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
import ipaddress
import threading
import time
from typing import Any
import uuid

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import jwt
from pydantic import BaseModel, Field
import pyotp
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import AuditLog, BotState, User, UserExchangeKey
from app.db.session import get_db
from app.exchange.adapter import BinanceDemoAdapter, assert_api_key_no_withdrawals
from app.observability.alerts import dispatch_alert
from app.safety import SafetyViolationError
from app.security.crypto import (
    decrypt_secret,
    encrypt_secret,
    generate_one_time_token,
    hash_one_time_token,
)

_hasher = PasswordHasher()
_bearer = HTTPBearer(auto_error=False)
JWT_ALGORITHM = "HS256"
JWT_EXPIRY_HOURS = 12

LOGIN_RATE_LIMIT_MAX_FAILURES = 5
LOGIN_RATE_LIMIT_WINDOW_SECONDS = 60.0
AUTH_SENSITIVE_MAX_REQUESTS = 5
AUTH_SENSITIVE_WINDOW_SECONDS = 600.0
_login_failures: dict[str, deque[float]] = defaultdict(deque)
_sensitive_auth_hits: dict[str, deque[float]] = defaultdict(deque)
_login_rate_lock = threading.Lock()

# Revoked JWT IDs (jti -> exp unix timestamp) so logout / password reset invalidates active tokens immediately.
_revoked_jtis: dict[str, float] = {}
_revoked_lock = threading.Lock()


def reset_login_rate_limiter() -> None:
    """Clear in-memory auth rate limit counters and revoked token cache (used by tests)."""
    with _login_rate_lock:
        _login_failures.clear()
        _sensitive_auth_hits.clear()
    with _revoked_lock:
        _revoked_jtis.clear()


def _check_and_record_sensitive_rate_limit(
    key: str,
    max_requests: int = AUTH_SENSITIVE_MAX_REQUESTS,
    window_seconds: float = AUTH_SENSITIVE_WINDOW_SECONDS,
    now_mono: float | None = None,
) -> int | None:
    """Sliding-window rate limiter for /register and /password-reset endpoints.
    Returns Retry-After seconds if exceeded, else records the hit and returns None."""
    now = time.monotonic() if now_mono is None else now_mono
    cutoff = now - window_seconds
    with _login_rate_lock:
        bucket = _sensitive_auth_hits[key]
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= max_requests:
            return max(1, int(window_seconds - (now - bucket[0])) + 1)
        bucket.append(now)
    return None


def revoke_token_jti(jti: str, exp_ts: float) -> None:
    """Revoke a JWT ID until its expiry timestamp."""
    if not jti:
        return
    now_ts = time.time()
    with _revoked_lock:
        expired = [k for k, v in _revoked_jtis.items() if v <= now_ts]
        for k in expired:
            _revoked_jtis.pop(k, None)
        _revoked_jtis[jti] = exp_ts


def is_token_jti_revoked(jti: str | None) -> bool:
    if not jti:
        return False
    now_ts = time.time()
    with _revoked_lock:
        exp_ts = _revoked_jtis.get(jti)
        if exp_ts is None:
            return False
        if exp_ts <= now_ts:
            _revoked_jtis.pop(jti, None)
            return False
        return True


def _is_trusted_proxy_host(host: str | None) -> bool:
    if not host:
        return False
    if host in ("testclient", "localhost", "127.0.0.1", "::1"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip.is_loopback
    except ValueError:
        return False


def _client_ip(request: Request | None) -> str:
    if request is None:
        return "internal"
    peer = request.client.host if (request.client and request.client.host) else "unknown"
    if _is_trusted_proxy_host(peer):
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            first_ip = fwd.split(",")[0].strip()
            if first_ip:
                return first_ip
    return peer


def _client_rate_key(request: Request) -> str:
    return f"ip:{_client_ip(request)}"


def _check_login_rate_limit(key: str, now_mono: float | None = None) -> int | None:
    """Return Retry-After seconds if key is currently rate-limited, else None."""
    now = time.monotonic() if now_mono is None else now_mono
    cutoff = now - LOGIN_RATE_LIMIT_WINDOW_SECONDS
    with _login_rate_lock:
        bucket = _login_failures[key]
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= LOGIN_RATE_LIMIT_MAX_FAILURES:
            retry_after = max(1, int(LOGIN_RATE_LIMIT_WINDOW_SECONDS - (now - bucket[0])) + 1)
            return retry_after
    return None


def _record_login_failure(key: str, now_mono: float | None = None) -> None:
    now = time.monotonic() if now_mono is None else now_mono
    cutoff = now - LOGIN_RATE_LIMIT_WINDOW_SECONDS
    with _login_rate_lock:
        bucket = _login_failures[key]
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        bucket.append(now)


def _clear_login_failures(key: str) -> None:
    with _login_rate_lock:
        _login_failures.pop(key, None)


def record_audit_log(
    session: Session,
    action: str,
    resource: str,
    user: User | None = None,
    detail: str | None = None,
    ip_address: str | None = None,
) -> AuditLog:
    row = AuditLog(
        user_id=user.id if user else None,
        username=user.username if user else None,
        action=action,
        resource=resource,
        detail=detail,
        ip_address=ip_address,
    )
    session.add(row)
    session.commit()
    return row


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)
    totp_code: str | None = Field(default=None, max_length=16)


class RegisterRequest(BaseModel):
    username: str = Field(min_length=3, max_length=64, pattern="^[A-Za-z0-9_.-]+$")
    email: str = Field(min_length=5, max_length=255)
    password: str = Field(min_length=10, max_length=256)
    terms_accepted: bool = False


class VerifyEmailRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    token: str = Field(min_length=10, max_length=256)


class PasswordResetRequestBody(BaseModel):
    email: str = Field(min_length=5, max_length=255)


class PasswordResetConfirmBody(BaseModel):
    email: str = Field(min_length=5, max_length=255)
    token: str = Field(min_length=10, max_length=256)
    new_password: str = Field(min_length=10, max_length=256)


class ChangePasswordBody(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=10, max_length=256)


class TotpCodeBody(BaseModel):
    code: str = Field(min_length=6, max_length=12)


class DemoKeysUpsertBody(BaseModel):
    exchange_name: str = Field(default="binance_demo", pattern="^binance_demo$")
    api_key: str = Field(min_length=8, max_length=256)
    api_secret: str = Field(min_length=8, max_length=256)
    permissions_override: dict[str, Any] | None = None


class UserApprovalBody(BaseModel):
    approved: bool = True


class UserKillSwitchBody(BaseModel):
    reason: str = Field(default="manual_user_kill_switch", min_length=1, max_length=256)


class DeleteAccountBody(BaseModel):
    password: str = Field(min_length=1, max_length=256)
    confirm_phrase: str = Field(min_length=1, max_length=64)


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, plain_password: str) -> bool:
    try:
        return _hasher.verify(password_hash, plain_password)
    except VerifyMismatchError:
        return False


def create_access_token(
    username: str,
    role: str = "admin",
    user_id: int | None = None,
    token_version: int = 1,
    expires_delta: timedelta | None = None,
) -> str:
    settings = get_settings()
    now = datetime.now(timezone.utc)
    delta = expires_delta if expires_delta is not None else timedelta(hours=JWT_EXPIRY_HOURS)
    payload: dict[str, object] = {
        "sub": username,
        "role": role,
        "jti": uuid.uuid4().hex,
        "tv": int(token_version),
        "iat": int(now.timestamp()),
        "exp": int((now + delta).timestamp()),
    }
    if user_id is not None:
        payload["uid"] = int(user_id)
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=JWT_ALGORITHM)


def ensure_admin_user(session: Session) -> User | None:
    """Seed initial admin user from ADMIN_USERNAME / ADMIN_PASSWORD in .env if not already present."""
    settings = get_settings()
    if not settings.admin_username or not settings.admin_password:
        return None
    existing = session.scalar(select(User).where(User.username == settings.admin_username))
    if existing is not None:
        return existing
    user = User(
        username=settings.admin_username,
        email=settings.alert_email_to or None,
        password_hash=hash_password(settings.admin_password),
        role="admin",
        email_verified=True,
        is_approved=True,
        is_active=True,
        terms_accepted_at=datetime.now(timezone.utc),
    )
    session.add(user)
    session.commit()
    session.refresh(user)
    return user


def require_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: Session = Depends(get_db),
) -> User:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )
    settings = get_settings()
    try:
        payload = jwt.decode(
            credentials.credentials,
            settings.jwt_secret_key,
            algorithms=[JWT_ALGORITHM],
        )
        username = str(payload.get("sub") or "")
        jti = str(payload.get("jti") or "")
        tv = int(payload.get("tv") or 1)
    except jwt.PyJWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token.",
        ) from exc

    if jti and is_token_jti_revoked(jti):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session has been revoked. Please sign in again.",
        )

    user = db.scalar(select(User).where(User.username == username))
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or deactivated.",
        )
    if int(user.token_version or 1) != tv:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session invalidated after credential change. Please sign in again.",
        )
    return user


def require_admin_user(current_user: User = Depends(require_current_user)) -> User:
    if current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required.",
        )
    return current_user


def build_auth_router(db_dep=get_db) -> APIRouter:
    router = APIRouter(prefix="/api", tags=["auth", "multiuser"])

    @router.post("/auth/register")
    def register(
        body: RegisterRequest, request: Request, db: Session = Depends(db_dep)
    ) -> dict[str, object]:
        reg_retry = _check_and_record_sensitive_rate_limit(f"register:ip:{_client_ip(request)}")
        if reg_retry is not None:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many registration attempts. Try again in {reg_retry}s.",
                headers={"Retry-After": str(reg_retry)},
            )
        if not body.terms_accepted:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="You must accept the Demo-Only Terms & Risk Disclaimer to register.",
            )
        email_norm = body.email.strip().lower()
        if "@" not in email_norm or "." not in email_norm.split("@")[-1]:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid email address.")
        if db.scalar(select(User).where(User.username == body.username)) is not None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Username already exists.")
        if db.scalar(select(User).where(User.email == email_norm)) is not None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email already registered.")

        raw_token, token_hash = generate_one_time_token()
        user = User(
            username=body.username,
            email=email_norm,
            password_hash=hash_password(body.password),
            role="trader",
            email_verified=False,
            is_approved=False,
            is_active=True,
            verification_token_hash=token_hash,
            terms_accepted_at=datetime.now(timezone.utc),
        )
        db.add(user)
        db.commit()
        db.refresh(user)

        record_audit_log(
            db,
            action="user_registered",
            resource=f"user:{user.id}",
            user=user,
            detail="Pending email verification and admin approval",
            ip_address=_client_ip(request),
        )
        dispatch_alert(
            db,
            severity="INFO",
            category="user_registration",
            message=f"New demo user '{user.username}' registered and awaits admin approval.",
        )
        return {
            "id": user.id,
            "username": user.username,
            "email": user.email,
            "role": user.role,
            "email_verified": False,
            "is_approved": False,
            "verification_token_preview": raw_token if not get_settings().resend_api_key else None,
            "message": "Registration submitted. Verify your email and wait for admin approval.",
        }

    @router.post("/auth/verify-email")
    def verify_email(
        body: VerifyEmailRequest, request: Request, db: Session = Depends(db_dep)
    ) -> dict[str, object]:
        user = db.scalar(select(User).where(User.username == body.username))
        if user is None or not user.verification_token_hash:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid verification token.")
        if hash_one_time_token(body.token) != user.verification_token_hash:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid verification token.")
        user.email_verified = True
        user.verification_token_hash = None
        db.commit()
        record_audit_log(db, "email_verified", f"user:{user.id}", user=user, ip_address=_client_ip(request))
        return {"username": user.username, "email_verified": True, "is_approved": user.is_approved}

    @router.post("/auth/password-reset/request")
    def request_password_reset(
        body: PasswordResetRequestBody, request: Request, db: Session = Depends(db_dep)
    ) -> dict[str, object]:
        email_norm = body.email.strip().lower()
        retry_ip = _check_and_record_sensitive_rate_limit(f"pwreset:ip:{_client_ip(request)}")
        retry_email = _check_and_record_sensitive_rate_limit(f"pwreset:email:{email_norm}")
        retry_after = retry_ip or retry_email
        if retry_after is not None:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many password reset requests. Try again in {retry_after}s.",
                headers={"Retry-After": str(retry_after)},
            )
        user = db.scalar(select(User).where(User.email == email_norm))
        preview: str | None = None
        if user is not None and user.is_active:
            raw_token, token_hash = generate_one_time_token()
            user.reset_token_hash = token_hash
            user.reset_token_expires_at = datetime.now(timezone.utc) + timedelta(minutes=30)
            db.commit()
            record_audit_log(
                db, "password_reset_requested", f"user:{user.id}", user=user, ip_address=_client_ip(request)
            )
            if not get_settings().resend_api_key:
                preview = raw_token
        return {
            "status": "ok",
            "message": "If the email is registered, a reset token has been issued (expires in 30 minutes).",
            "reset_token_preview": preview,
        }

    @router.post("/auth/password-reset/confirm")
    def confirm_password_reset(
        body: PasswordResetConfirmBody, request: Request, db: Session = Depends(db_dep)
    ) -> dict[str, object]:
        email_norm = body.email.strip().lower()
        retry_after = _check_and_record_sensitive_rate_limit(
            f"pwconfirm:ip:{_client_ip(request)}"
        ) or _check_and_record_sensitive_rate_limit(f"pwconfirm:email:{email_norm}")
        if retry_after is not None:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many password reset confirmation attempts. Try again in {retry_after}s.",
                headers={"Retry-After": str(retry_after)},
            )
        user = db.scalar(select(User).where(User.email == email_norm))
        now = datetime.now(timezone.utc)
        if (
            user is None
            or not user.reset_token_hash
            or not user.reset_token_expires_at
            or user.reset_token_expires_at.replace(tzinfo=timezone.utc) < now
            or hash_one_time_token(body.token) != user.reset_token_hash
        ):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired reset token.")

        user.password_hash = hash_password(body.new_password)
        user.reset_token_hash = None
        user.reset_token_expires_at = None
        user.token_version = int(user.token_version or 1) + 1  # invalidate all prior JWTs
        db.commit()
        record_audit_log(
            db, "password_reset_confirmed", f"user:{user.id}", user=user, ip_address=_client_ip(request)
        )
        return {"status": "password_updated", "sessions_revoked": True}

    @router.post("/auth/login")
    def login(body: LoginRequest, request: Request, db: Session = Depends(db_dep)) -> dict[str, object]:
        ip_key = _client_rate_key(request)
        user_key = f"user:{body.username.strip().lower()}"
        retry_after = _check_login_rate_limit(ip_key) or _check_login_rate_limit(user_key)
        if retry_after is not None:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many failed login attempts. Try again in {retry_after}s.",
                headers={"Retry-After": str(retry_after)},
            )
        ensure_admin_user(db)
        user = db.scalar(select(User).where(User.username == body.username))
        if user is None or not user.is_active or not verify_password(user.password_hash, body.password):
            _record_login_failure(ip_key)
            _record_login_failure(user_key)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid username or password.",
            )
        if not user.email_verified:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Email address not verified yet.",
            )
        if not user.is_approved:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Account is pending admin approval.",
            )
        if user.totp_enabled:
            if not body.totp_code or not user.totp_secret_encrypted:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="2FA TOTP code required.",
                )
            secret = decrypt_secret(user.totp_secret_encrypted)
            if not pyotp.TOTP(secret).verify(body.totp_code.strip(), valid_window=1):
                _record_login_failure(ip_key)
                _record_login_failure(user_key)
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid 2FA TOTP code.",
                )

        _clear_login_failures(ip_key)
        _clear_login_failures(user_key)
        token = create_access_token(
            user.username,
            user.role,
            user_id=user.id,
            token_version=int(user.token_version or 1),
        )
        record_audit_log(db, "login", f"user:{user.id}", user=user, ip_address=_client_ip(request))
        return {
            "access_token": token,
            "token_type": "bearer",
            "username": user.username,
            "role": user.role,
            "totp_enabled": bool(user.totp_enabled),
        }

    @router.post("/auth/logout")
    def logout(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
        current_user: User = Depends(require_current_user),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        if credentials is not None:
            settings = get_settings()
            try:
                payload = jwt.decode(
                    credentials.credentials,
                    settings.jwt_secret_key,
                    algorithms=[JWT_ALGORITHM],
                )
                jti = str(payload.get("jti") or "")
                exp_ts = float(payload.get("exp") or (time.time() + JWT_EXPIRY_HOURS * 3600))
                if jti:
                    revoke_token_jti(jti, exp_ts)
            except jwt.PyJWTError:
                pass
        record_audit_log(db, "logout", f"user:{current_user.id}", user=current_user, ip_address=_client_ip(request))
        return {"status": "logged_out", "revoked": True}

    @router.get("/auth/me")
    def me(current_user: User = Depends(require_current_user)) -> dict[str, object]:
        return {
            "id": current_user.id,
            "username": current_user.username,
            "email": current_user.email,
            "role": current_user.role,
            "email_verified": bool(current_user.email_verified),
            "is_approved": bool(current_user.is_approved),
            "totp_enabled": bool(current_user.totp_enabled),
            "kill_switch_triggered": bool(current_user.kill_switch_triggered),
            "kill_switch_reason": current_user.kill_switch_reason,
        }

    @router.post("/auth/change-password")
    def change_password(
        body: ChangePasswordBody,
        request: Request,
        current_user: User = Depends(require_current_user),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        if not verify_password(current_user.password_hash, body.current_password):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Current password is incorrect.",
            )
        if body.current_password == body.new_password:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="New password must differ from current password.",
            )
        current_user.password_hash = hash_password(body.new_password)
        current_user.token_version = int(current_user.token_version or 1) + 1
        db.commit()
        new_token = create_access_token(
            current_user.username,
            current_user.role,
            user_id=current_user.id,
            token_version=int(current_user.token_version),
        )
        record_audit_log(
            db,
            "password_changed",
            f"user:{current_user.id}",
            user=current_user,
            detail="Previous sessions revoked via token_version increment",
            ip_address=_client_ip(request),
        )
        return {
            "status": "password_changed",
            "previous_sessions_revoked": True,
            "access_token": new_token,
            "token_type": "bearer",
        }

    @router.post("/auth/2fa/setup")
    def setup_2fa(
        request: Request,
        current_user: User = Depends(require_current_user),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        secret = pyotp.random_base32()
        current_user.totp_secret_encrypted = encrypt_secret(secret)
        current_user.totp_enabled = False
        db.commit()
        uri = pyotp.TOTP(secret).provisioning_uri(name=current_user.username, issuer_name="AegisQuant Demo")
        record_audit_log(db, "2fa_setup_initiated", f"user:{current_user.id}", user=current_user, ip_address=_client_ip(request))
        return {"secret": secret, "otpauth_uri": uri, "totp_enabled": False}

    @router.post("/auth/2fa/enable")
    def enable_2fa(
        body: TotpCodeBody,
        request: Request,
        current_user: User = Depends(require_current_user),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        if not current_user.totp_secret_encrypted:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Run 2FA setup first.")
        secret = decrypt_secret(current_user.totp_secret_encrypted)
        if not pyotp.TOTP(secret).verify(body.code.strip(), valid_window=1):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid 2FA verification code.")
        current_user.totp_enabled = True
        db.commit()
        record_audit_log(db, "2fa_enabled", f"user:{current_user.id}", user=current_user, ip_address=_client_ip(request))
        return {"totp_enabled": True}

    @router.post("/auth/2fa/disable")
    def disable_2fa(
        body: TotpCodeBody,
        request: Request,
        current_user: User = Depends(require_current_user),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        if not current_user.totp_enabled or not current_user.totp_secret_encrypted:
            return {"totp_enabled": False}
        secret = decrypt_secret(current_user.totp_secret_encrypted)
        if not pyotp.TOTP(secret).verify(body.code.strip(), valid_window=1):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid 2FA code.")
        current_user.totp_enabled = False
        current_user.totp_secret_encrypted = None
        db.commit()
        record_audit_log(db, "2fa_disabled", f"user:{current_user.id}", user=current_user, ip_address=_client_ip(request))
        return {"totp_enabled": False}

    @router.put("/account/demo-keys")
    def save_user_demo_keys(
        body: DemoKeysUpsertBody,
        request: Request,
        current_user: User = Depends(require_current_user),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        """Connect a user's own Binance DEMO API keys (encrypted at rest; never returned; rejects withdrawal keys)."""
        try:
            if body.permissions_override is not None:
                assert_api_key_no_withdrawals(body.permissions_override)
            else:
                adapter = BinanceDemoAdapter(api_key=body.api_key, api_secret=body.api_secret)
                adapter.verify_key_permissions_no_withdrawals()
        except SafetyViolationError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

        existing = db.scalar(
            select(UserExchangeKey).where(
                UserExchangeKey.user_id == current_user.id,
                UserExchangeKey.exchange_name == "binance_demo",
            )
        )
        key_enc = encrypt_secret(body.api_key.strip())
        sec_enc = encrypt_secret(body.api_secret.strip())
        last4 = body.api_key.strip()[-4:]
        if existing is None:
            existing = UserExchangeKey(
                user_id=current_user.id,
                exchange_name="binance_demo",
                api_key_encrypted=key_enc,
                api_secret_encrypted=sec_enc,
                key_last4=last4,
                verified_no_withdrawals=True,
            )
            db.add(existing)
        else:
            existing.api_key_encrypted = key_enc
            existing.api_secret_encrypted = sec_enc
            existing.key_last4 = last4
            existing.verified_no_withdrawals = True
            existing.updated_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(existing)
        record_audit_log(
            db,
            "demo_keys_updated",
            f"user_keys:{current_user.id}",
            user=current_user,
            detail=f"exchange=binance_demo key_last4={last4}",
            ip_address=_client_ip(request),
        )
        # NEVER return api_key or api_secret!
        return {
            "connected": True,
            "exchange_name": existing.exchange_name,
            "key_last4": existing.key_last4,
            "verified_no_withdrawals": bool(existing.verified_no_withdrawals),
            "updated_at": existing.updated_at.isoformat() if existing.updated_at else None,
        }

    @router.get("/account/demo-keys")
    def get_user_demo_keys_status(
        current_user: User = Depends(require_current_user),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        row = db.scalar(
            select(UserExchangeKey).where(
                UserExchangeKey.user_id == current_user.id,
                UserExchangeKey.exchange_name == "binance_demo",
            )
        )
        if row is None:
            return {"connected": False, "exchange_name": "binance_demo", "key_last4": None}
        return {
            "connected": True,
            "exchange_name": row.exchange_name,
            "key_last4": row.key_last4,
            "verified_no_withdrawals": bool(row.verified_no_withdrawals),
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        }

    @router.delete("/account/demo-keys")
    def delete_user_demo_keys(
        request: Request,
        current_user: User = Depends(require_current_user),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        row = db.scalar(
            select(UserExchangeKey).where(
                UserExchangeKey.user_id == current_user.id,
                UserExchangeKey.exchange_name == "binance_demo",
            )
        )
        if row is not None:
            db.delete(row)
            db.commit()
            record_audit_log(
                db, "demo_keys_deleted", f"user_keys:{current_user.id}", user=current_user, ip_address=_client_ip(request)
            )
        return {"connected": False, "deleted": True}

    @router.post("/account/kill-switch")
    def user_kill_switch(
        body: UserKillSwitchBody,
        request: Request,
        current_user: User = Depends(require_current_user),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        """Per-user Kill Switch (never affects other users)."""
        current_user.kill_switch_triggered = True
        current_user.kill_switch_reason = body.reason
        db.commit()
        record_audit_log(
            db,
            "user_kill_switch_triggered",
            f"user:{current_user.id}",
            user=current_user,
            detail=body.reason,
            ip_address=_client_ip(request),
        )
        return {
            "user_id": current_user.id,
            "kill_switch_triggered": True,
            "kill_switch_reason": current_user.kill_switch_reason,
        }

    @router.post("/account/kill-switch/reset")
    def reset_user_kill_switch(
        request: Request,
        current_user: User = Depends(require_current_user),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        current_user.kill_switch_triggered = False
        current_user.kill_switch_reason = None
        db.commit()
        record_audit_log(
            db, "user_kill_switch_reset", f"user:{current_user.id}", user=current_user, ip_address=_client_ip(request)
        )
        return {"user_id": current_user.id, "kill_switch_triggered": False}

    @router.delete("/account/me")
    def delete_own_account(
        body: DeleteAccountBody,
        request: Request,
        current_user: User = Depends(require_current_user),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        if body.confirm_phrase.strip() != "DELETE MY ACCOUNT":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Confirmation phrase must be 'DELETE MY ACCOUNT'.",
            )
        if not verify_password(current_user.password_hash, body.password):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect password.")
        # Purge user's encrypted demo keys and deactivate account + invalidate all tokens
        keys = db.scalars(select(UserExchangeKey).where(UserExchangeKey.user_id == current_user.id)).all()
        for k in keys:
            db.delete(k)
        current_user.is_active = False
        current_user.totp_enabled = False
        current_user.totp_secret_encrypted = None
        current_user.token_version = int(current_user.token_version or 1) + 1
        db.commit()
        record_audit_log(
            db, "account_deleted", f"user:{current_user.id}", user=current_user, ip_address=_client_ip(request)
        )
        return {"status": "account_deleted", "keys_purged": len(keys)}

    @router.get("/audit-logs")
    def list_audit_logs(
        limit: int = Query(default=100, ge=1, le=500),
        current_user: User = Depends(require_current_user),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        stmt = select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit)
        if current_user.role != "admin":
            stmt = stmt.where(AuditLog.user_id == current_user.id)
        rows = db.scalars(stmt).all()
        return {
            "count": len(rows),
            "logs": [
                {
                    "id": r.id,
                    "user_id": r.user_id,
                    "username": r.username,
                    "action": r.action,
                    "resource": r.resource,
                    "detail": r.detail,
                    "ip_address": r.ip_address,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                }
                for r in rows
            ],
        }

    @router.get("/admin/users")
    def admin_list_users(
        _admin: User = Depends(require_admin_user), db: Session = Depends(db_dep)
    ) -> dict[str, object]:
        users = db.scalars(select(User).order_by(User.created_at.desc())).all()
        return {
            "count": len(users),
            "users": [
                {
                    "id": u.id,
                    "username": u.username,
                    "email": u.email,
                    "role": u.role,
                    "email_verified": bool(u.email_verified),
                    "is_approved": bool(u.is_approved),
                    "is_active": bool(u.is_active),
                    "totp_enabled": bool(u.totp_enabled),
                    "kill_switch_triggered": bool(u.kill_switch_triggered),
                    "created_at": u.created_at.isoformat() if u.created_at else None,
                }
                for u in users
            ],
        }

    @router.post("/admin/users/{user_id}/approve")
    def admin_approve_user(
        user_id: int,
        body: UserApprovalBody,
        request: Request,
        admin: User = Depends(require_admin_user),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        target = db.get(User, user_id)
        if target is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")
        target.is_approved = bool(body.approved)
        db.commit()
        record_audit_log(
            db,
            "admin_user_approval",
            f"user:{target.id}",
            user=admin,
            detail=f"target={target.username} approved={target.is_approved}",
            ip_address=_client_ip(request),
        )
        return {"id": target.id, "username": target.username, "is_approved": target.is_approved}

    @router.post("/admin/global-kill-switch")
    def admin_global_kill_switch(
        body: UserKillSwitchBody,
        request: Request,
        admin: User = Depends(require_admin_user),
        db: Session = Depends(db_dep),
    ) -> dict[str, object]:
        """Admin Global Kill Switch: stops ALL bots and trips Kill Switch for ALL users immediately."""
        bots = db.scalars(select(BotState)).all()
        for b in bots:
            b.running = False
            b.kill_switch_triggered = True
            b.kill_switch_reason = f"GLOBAL_KILL_SWITCH: {body.reason}"
            b.updated_at = datetime.now(timezone.utc)
        users = db.scalars(select(User)).all()
        for u in users:
            u.kill_switch_triggered = True
            u.kill_switch_reason = f"GLOBAL_KILL_SWITCH: {body.reason}"
        db.commit()
        record_audit_log(
            db,
            "admin_global_kill_switch",
            "system:all",
            user=admin,
            detail=f"bots={len(bots)} users={len(users)} reason={body.reason}",
            ip_address=_client_ip(request),
        )
        dispatch_alert(
            db,
            severity="CRITICAL",
            category="global_kill_switch",
            message=f"ADMIN GLOBAL KILL SWITCH triggered by {admin.username}: {body.reason}",
        )
        return {
            "global_kill_switch_triggered": True,
            "bots_halted": len(bots),
            "users_halted": len(users),
            "reason": body.reason,
        }

    return router
