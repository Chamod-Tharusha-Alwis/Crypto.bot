"""Module 8: Argon2 password hashing, sliding-window login rate limiting, and JWT Bearer auth."""

from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
import threading
import time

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


def reset_login_rate_limiter() -> None:
    """Clear in-memory failed login counters (used by tests)."""
    with _login_rate_lock:
        _login_failures.clear()


def _client_rate_key(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        first_ip = fwd.split(",")[0].strip()
        if first_ip:
            return first_ip
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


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


def create_access_token(username: str, role: str = "admin") -> str:
    settings = get_settings()
    now = datetime.now(timezone.utc)
    payload = {
        "sub": username,
        "role": role,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=JWT_EXPIRY_HOURS)).timestamp()),
    }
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
    except jwt.PyJWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token.",
        ) from exc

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
        rate_key = _client_rate_key(request)
        retry_after = _check_login_rate_limit(rate_key)
        if retry_after is not None:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many failed login attempts. Try again in {retry_after}s.",
                headers={"Retry-After": str(retry_after)},
            )
        ensure_admin_user(db)
        user = db.scalar(select(User).where(User.username == body.username))
        if user is None or not verify_password(user.password_hash, body.password):
            _record_login_failure(rate_key)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid username or password.",
            )
        _clear_login_failures(rate_key)
        token = create_access_token(user.username, user.role)
        return {
            "access_token": token,
            "token_type": "bearer",
            "username": user.username,
            "role": user.role,
        }

    @router.get("/me")
    def me(current_user: User = Depends(require_current_user)) -> dict[str, str]:
        return {"username": current_user.username, "role": current_user.role}

    return router
