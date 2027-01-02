"""Structured JSON logging with mandatory secret redaction and PostgreSQL persistence."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import re
import sys
from typing import Any

from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import SystemLog

logger = logging.getLogger("trading_bot")


def ensure_trading_bot_logger_ready() -> logging.Logger:
    """Ensure trading_bot logger stays enabled at INFO with a stdout handler even after
    uvicorn or Alembic dictConfig/fileConfig runs."""
    logger.disabled = False
    if logger.level == logging.NOTSET or logger.level > logging.INFO:
        logger.setLevel(logging.INFO)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setLevel(logging.INFO)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
    logger.propagate = False
    return logger


ensure_trading_bot_logger_ready()

SENSITIVE_KEY_SUBSTRINGS: tuple[str, ...] = (
    "secret",
    "password",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "private_key",
)


def _known_secret_values() -> list[str]:
    settings = get_settings()
    candidates = [
        settings.binance_demo_api_key,
        settings.binance_demo_api_secret,
        settings.binance_real_api_key,
        settings.binance_real_api_secret,
        settings.mt5_ea_bridge_token,
        settings.jwt_secret_key,
        settings.admin_password,
        settings.resend_api_key,
    ]
    return [c for c in candidates if c and len(c) >= 4]


_INLINE_SECRET_RE = re.compile(
    r"(?i)(\b(?:api[_-]?key|api[_-]?secret|secret|password|passwd|token|x-mbx-apikey)\b\s*[:=]\s*|\bBearer\s+)([^\s,;\"'&]+)"
)


def redact_text(text: str) -> str:
    redacted = text
    for secret in _known_secret_values():
        if secret in redacted:
            redacted = redacted.replace(secret, "[REDACTED]")
    redacted = _INLINE_SECRET_RE.sub(r"\1[REDACTED]", redacted)
    return redacted


def redact_dict(data: dict[str, Any] | None) -> dict[str, Any] | None:
    if data is None:
        return None
    out: dict[str, Any] = {}
    for k, v in data.items():
        key_l = str(k).lower()
        if any(sub in key_l for sub in SENSITIVE_KEY_SUBSTRINGS):
            out[k] = "[REDACTED]"
        elif isinstance(v, dict):
            out[k] = redact_dict(v)
        elif isinstance(v, str):
            out[k] = redact_text(v)
        else:
            out[k] = v
    return out


def record_system_log(
    session: Session | None,
    level: str,
    module: str,
    message: str,
    context: dict[str, Any] | None = None,
) -> SystemLog | None:
    """Emit structured JSON log (with all secrets redacted) and persist to PostgreSQL if session given."""
    clean_level = level.upper().strip()
    clean_msg = redact_text(message)
    clean_ctx = redact_dict(context)

    payload = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "level": clean_level,
        "module": module,
        "message": clean_msg,
        "context": clean_ctx,
    }
    py_level = getattr(logging, clean_level, logging.INFO)
    ensure_trading_bot_logger_ready().log(py_level, json.dumps(payload, default=str))

    if session is None:
        return None

    row = SystemLog(
        level=clean_level,
        module=module,
        message=clean_msg,
        context_json=clean_ctx,
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return row
