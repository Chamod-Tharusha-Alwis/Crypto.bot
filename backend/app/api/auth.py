"""Module 8: Argon2 password hashing, sliding-window login rate limiting, and JWT Bearer auth."""

from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
import ipaddress
import threading
import time
import uuid

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import jwt
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import User
from app.db.session import get_db

_hasher = PasswordHasher()
_bearer = HTTPBearer(auto_error=False)
JWT_ALGORITHM = "HS256"
JWT_EXPIRY_HOURS = 12

LOGIN_RATE_LIMIT_MAX_FAILURES = 5
LOGIN_RATE_LIMIT_WINDOW_SECONDS = 60.0
_login_failures: dict[str, deque[float]] = defaultdict(deque)
_login_rate_lock = threading.Lock()

# Revoked JWT IDs (jti -> exp unix timestamp) so logout / password reset invalidates active tokens immediately.
_revoked_jtis: dict[str, float] = {}
_revoked_lock = threading.Lock()


def reset_login_rate_limiter() -> None:
    """Clear in-memory failed login counters and revoked token cache (used by tests)."""
    with _login_rate_lock:
        _login_failures.clear()
    with _revoked_lock:
        _revoked_jtis.clear()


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


def _client_rate_key(request: Request) -> str:
    peer = request.client.host if (request.client and request.client.host) else "unknown"
    if _is_trusted_proxy_host(peer):
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            first_ip = fwd.split(",")[0].strip()
            if first_ip:
                return f"ip:{first_ip}"
    return f"ip:{peer}"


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


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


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
    expires_delta: timedelta | None = None,
) -> str:
    settings = get_settings()
    now = datetime.now(timezone.utc)
    delta = expires_delta if expires_delta is not None else timedelta(hours=JWT_EXPIRY_HOURS)
    payload: dict[str, object] = {
        "sub": username,
        "role": role,
        "jti": uuid.uuid4().hex,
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
        password_hash=hash_password(settings.admin_password),
        role="admin",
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
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found.",
        )
    return user


def build_auth_router(db_dep=get_db) -> APIRouter:
    router = APIRouter(prefix="/api/auth", tags=["auth"])

    @router.post("/login")
    def login(body: LoginRequest, request: Request, db: Session = Depends(db_dep)) -> dict[str, str]:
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
        if user is None or not verify_password(user.password_hash, body.password):
            _record_login_failure(ip_key)
            _record_login_failure(user_key)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid username or password.",
            )
        _clear_login_failures(ip_key)
        _clear_login_failures(user_key)
        token = create_access_token(user.username, user.role, user_id=user.id)
        return {
            "access_token": token,
            "token_type": "bearer",
            "username": user.username,
            "role": user.role,
        }

    @router.post("/logout")
    def logout(
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
        _current_user: User = Depends(require_current_user),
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
        return {"status": "logged_out", "revoked": True}

    @router.get("/me")
    def me(current_user: User = Depends(require_current_user)) -> dict[str, str]:
        return {"username": current_user.username, "role": current_user.role}

    return router
