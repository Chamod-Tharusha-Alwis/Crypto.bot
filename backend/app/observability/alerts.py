"""Error and risk alert persistence + Resend HTTPS Email API + optional webhook (secret-safe).

Protections:
- NEVER sends real outbound email during pytest runs or when EMAIL_ALERTS_ENABLED=false
  (injected mock http_client in unit tests is still allowed).
- Deduplicates repeated alerts by cooldown window (INFO=6h, WARNING=2h, CRITICAL=15m).
- Daily Resend budget (80/day) with a soft non-critical cap (25/day), reserving >=55/day
  exclusively for CRITICAL alerts (kill switch, unprotected SL, daily loss limit) & daily summary.
- Checks exact Resend HTTP status code (never reports delivered=True on non-2xx), logs failures,
  and exposes Resend health telemetry so System Health turns Warning on 429/errors.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import os
import re
import threading
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import Alert
from app.observability.logging import record_system_log, redact_text

RESEND_EMAILS_URL = "https://api.resend.com/emails"

# Quota & cooldown configuration (keeps usage safely below Resend's 100/day free tier)
DAILY_RESEND_BUDGET = 80
DAILY_NON_CRITICAL_CAP = 25
COOLDOWN_SECONDS_BY_SEVERITY: dict[str, int] = {
    "INFO": 6 * 3600,       # 6 hours
    "WARNING": 2 * 3600,    # 2 hours
    "ERROR": 1 * 3600,      # 1 hour
    "CRITICAL": 15 * 60,    # 15 minutes for identical CRITICAL alerts
}
# Categories deduplicated by category alone (e.g., 30m safety filter scans repeating PAUSE)
CATEGORY_ONLY_DEDUP: frozenset[str] = frozenset(
    {
        "safety_filter_pause",
        "safety_filter_reduce",
        "hourly_collection_error",
        "pnl_mismatch",
        "order_sync_failure",
    }
)
# Repeating state categories persisted as ONE active DB Alert row (updated in place within 6h)
SINGLE_ACTIVE_DB_ALERT_CATEGORIES: frozenset[str] = frozenset(
    {
        "pnl_mismatch",
        "order_sync_failure",
    }
)

_alert_lock = threading.Lock()
_last_sent_by_key: dict[str, float] = {}
_daily_counts: dict[str, dict[str, int]] = {}  # utc_day -> {"total": int, "non_critical": int}
_resend_health: dict[str, Any] = {
    "last_success_at": None,
    "last_failure_at": None,
    "last_failure_status": None,
    "last_failure_error": None,
    "quota_exceeded_day": None,
}


def reset_alert_rate_limiter() -> None:
    """Clear in-memory alert dedup, daily counters, and Resend health state (used by tests)."""
    with _alert_lock:
        _last_sent_by_key.clear()
        _daily_counts.clear()
        _resend_health["last_success_at"] = None
        _resend_health["last_failure_at"] = None
        _resend_health["last_failure_status"] = None
        _resend_health["last_failure_error"] = None
        _resend_health["quota_exceeded_day"] = None


def get_resend_health_status(now_utc: datetime | None = None) -> dict[str, Any]:
    """Return latest Resend delivery health and daily usage counters for System Health."""
    now = now_utc or datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    with _alert_lock:
        counts = _daily_counts.get(today, {"total": 0, "non_critical": 0})
        last_ok = _resend_health["last_success_at"]
        last_fail = _resend_health["last_failure_at"]
        failing = bool(last_fail is not None and (last_ok is None or last_fail >= last_ok))
        return {
            "failing": failing,
            "quota_exceeded_today": _resend_health["quota_exceeded_day"] == today,
            "last_success_at": last_ok.isoformat() if isinstance(last_ok, datetime) else None,
            "last_failure_at": last_fail.isoformat() if isinstance(last_fail, datetime) else None,
            "last_failure_status": _resend_health["last_failure_status"],
            "last_failure_error": _resend_health["last_failure_error"],
            "sent_today_total": int(counts.get("total", 0)),
            "sent_today_non_critical": int(counts.get("non_critical", 0)),
            "daily_budget": DAILY_RESEND_BUDGET,
            "daily_non_critical_cap": DAILY_NON_CRITICAL_CAP,
        }


def is_real_email_allowed(has_injected_client: bool = False) -> tuple[bool, str | None]:
    """Prevent tests, CI, and local dev runs from ever sending real emails via Resend."""
    if has_injected_client:
        return True, None
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False, "blocked_in_pytest: real outbound email is disabled during tests"
    if os.environ.get("DISABLE_EMAIL_DELIVERY", "").strip().lower() in ("1", "true", "yes"):
        return False, "blocked: DISABLE_EMAIL_DELIVERY=1"
    settings = get_settings()
    if not settings.email_alerts_enabled:
        return False, "disabled: EMAIL_ALERTS_ENABLED=false (local/dev safe default)"
    return True, None


def _normalize_dedup_key(severity: str, category: str, message: str) -> str:
    cat = category.lower().strip()
    if cat in CATEGORY_ONLY_DEDUP:
        return f"{severity}:{cat}"
    # Normalize volatile numbers/timestamps so repeated identical errors deduplicate cleanly
    norm = re.sub(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?", "<TS>", message)
    norm = re.sub(r"\b\d+(?:\.\d+)?\b", "<N>", norm)
    digest = hashlib.sha256(norm.strip().encode("utf-8")).hexdigest()[:16]
    return f"{severity}:{cat}:{digest}"


def _check_dedup_and_quota(
    severity: str,
    category: str,
    message: str,
    now: datetime,
    bypass_rate_limit: bool = False,
) -> tuple[bool, str | None, str]:
    """Return (allowed, suppression_reason, dedup_key). Reserves quota for CRITICAL alerts."""
    dedup_key = _normalize_dedup_key(severity, category, message)
    if bypass_rate_limit:
        return True, None, dedup_key

    today = now.strftime("%Y-%m-%d")
    now_ts = now.timestamp()
    is_critical = severity == "CRITICAL"
    cooldown = COOLDOWN_SECONDS_BY_SEVERITY.get(severity, 3600)

    with _alert_lock:
        # Prune old UTC day buckets
        for day_k in list(_daily_counts.keys()):
            if day_k != today:
                _daily_counts.pop(day_k, None)
        counts = _daily_counts.setdefault(today, {"total": 0, "non_critical": 0})

        # 1. If Resend already returned 429 daily_quota_exceeded today, halt non-critical sends immediately.
        if _resend_health["quota_exceeded_day"] == today and not is_critical:
            return (
                False,
                "suppressed: Resend daily quota already exceeded today (non-critical paused)",
                dedup_key,
            )

        # 2. Per-key cooldown deduplication
        last_ts = _last_sent_by_key.get(dedup_key)
        if last_ts is not None and (now_ts - last_ts) < cooldown:
            rem = int(cooldown - (now_ts - last_ts))
            return (
                False,
                f"suppressed: duplicate {severity}/{category} within cooldown ({rem}s remaining)",
                dedup_key,
            )

        # 3. Daily quota caps — reserve majority of budget strictly for CRITICAL alerts
        if not is_critical and counts["non_critical"] >= DAILY_NON_CRITICAL_CAP:
            return (
                False,
                f"suppressed: non-critical daily cap reached ({counts['non_critical']}/{DAILY_NON_CRITICAL_CAP}; quota reserved for CRITICAL alerts)",
                dedup_key,
            )
        if counts["total"] >= DAILY_RESEND_BUDGET:
            return (
                False,
                f"suppressed: daily Resend budget reached ({counts['total']}/{DAILY_RESEND_BUDGET})",
                dedup_key,
            )

        return True, None, dedup_key


def _record_resend_success(now: datetime, severity: str, dedup_key: str | None) -> None:
    today = now.strftime("%Y-%m-%d")
    with _alert_lock:
        counts = _daily_counts.setdefault(today, {"total": 0, "non_critical": 0})
        counts["total"] += 1
        if severity != "CRITICAL":
            counts["non_critical"] += 1
        if dedup_key:
            _last_sent_by_key[dedup_key] = now.timestamp()
        _resend_health["last_success_at"] = now
        if _resend_health["quota_exceeded_day"] == today:
            _resend_health["quota_exceeded_day"] = None


def _record_resend_failure(now: datetime, status_code: int | None, error_msg: str) -> None:
    today = now.strftime("%Y-%m-%d")
    low = error_msg.lower()
    is_quota = status_code == 429 or "daily_quota_exceeded" in low or "rate_limit" in low
    with _alert_lock:
        _resend_health["last_failure_at"] = now
        _resend_health["last_failure_status"] = status_code
        _resend_health["last_failure_error"] = error_msg[:300]
        if is_quota:
            _resend_health["quota_exceeded_day"] = today


def send_resend_email(
    *,
    api_key: str,
    sender: str,
    recipient: str,
    subject: str,
    text_body: str,
    severity: str = "INFO",
    dedup_key: str | None = None,
    http_client: httpx.Client | None = None,
    session: Session | None = None,
    now_utc: datetime | None = None,
) -> tuple[bool, str | None, int | None]:
    """Send one email via Resend HTTPS API with strict HTTP status verification and failure logging.

    Returns (delivered, error_message, http_status_code).
    NEVER returns delivered=True on non-2xx HTTP status or network error.
    """
    now = now_utc or datetime.now(timezone.utc)
    allowed, block_reason = is_real_email_allowed(has_injected_client=(http_client is not None))
    if not allowed:
        return False, block_reason, None

    if not api_key or not recipient:
        return False, "RESEND_API_KEY or ALERT_EMAIL_TO not configured.", None

    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=10.0)
    try:
        resp = client.post(
            RESEND_EMAILS_URL,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "from": sender,
                "to": [recipient.strip()],
                "subject": subject,
                "text": text_body,
            },
        )
        status_code = int(resp.status_code)
        if 200 <= status_code < 300:
            _record_resend_success(now, severity=severity, dedup_key=dedup_key)
            return True, None, status_code

        # Parse Resend JSON error detail if available (e.g., 429 daily_quota_exceeded)
        detail = ""
        try:
            payload = resp.json()
            if isinstance(payload, dict):
                name = str(payload.get("name") or "")
                msg = str(payload.get("message") or payload.get("error") or "")
                detail = f"{name}: {msg}".strip(": ")
        except Exception:
            detail = (resp.text or "")[:200]
        err = redact_text(f"resend HTTP {status_code}: {detail or 'delivery failed'}")
        _record_resend_failure(now, status_code, err)
        if session is not None:
            record_system_log(session, "ERROR", "resend_email", err)
        return False, err, status_code
    except Exception as exc:
        err = redact_text(f"resend error: {exc}")
        _record_resend_failure(now, None, err)
        if session is not None:
            record_system_log(session, "ERROR", "resend_email", err)
        return False, err, None
    finally:
        if owns_client:
            client.close()


def dispatch_alert(
    session: Session,
    severity: str,
    category: str,
    message: str,
    webhook_url: str | None = None,
    resend_api_key: str | None = None,
    email_to: str | None = None,
    email_from: str | None = None,
    http_client: httpx.Client | None = None,
    bypass_rate_limit: bool = False,
    now_utc: datetime | None = None,
) -> Alert:
    """Persist a redacted alert in PostgreSQL and deliver via Resend HTTPS API and/or webhook
    with deduplication, rate-limiting, CRITICAL quota reservation, and strict HTTP status checking."""
    settings = get_settings()
    now = now_utc or datetime.now(timezone.utc)
    clean_msg = redact_text(message)
    sev = severity.upper().strip()

    api_key = resend_api_key if resend_api_key is not None else settings.resend_api_key
    recipient = email_to if email_to is not None else settings.alert_email_to
    sender = email_from if email_from is not None else settings.alert_email_from
    wh_url = webhook_url if webhook_url is not None else settings.alert_webhook_url

    delivered = False
    errors: list[str] = []

    # 1. Resend HTTPS Email API (with dedup + quota reservation + test/local block)
    if api_key and recipient:
        allowed_quota, suppress_reason, dedup_key = _check_dedup_and_quota(
            sev, category, clean_msg, now=now, bypass_rate_limit=bypass_rate_limit
        )
        if not allowed_quota:
            errors.append(suppress_reason or "suppressed by alert rate limiter")
            record_system_log(
                session,
                "INFO",
                "alerts",
                f"Alert email suppressed ({sev}/{category}): {suppress_reason}",
            )
        else:
            ok_email, email_err, _code = send_resend_email(
                api_key=api_key,
                sender=sender,
                recipient=recipient,
                subject=f"[DEMO TRADING BOT][{sev}] {category}",
                text_body=(
                    f"Mode: PAPER/DEMO ONLY (real money disabled)\n"
                    f"Severity: {sev}\n"
                    f"Category: {category}\n\n"
                    f"{clean_msg}\n"
                ),
                severity=sev,
                dedup_key=dedup_key,
                http_client=http_client,
                session=session,
                now_utc=now,
            )
            if ok_email:
                delivered = True
            elif email_err:
                errors.append(email_err)

    # 2. Optional webhook delivery (never hit real external webhooks during pytest without mock client)
    if wh_url and (http_client is not None or not os.environ.get("PYTEST_CURRENT_TEST")):
        owns_client = http_client is None
        client = http_client or httpx.Client(timeout=10.0)
        try:
            resp = client.post(
                wh_url,
                json={
                    "severity": sev,
                    "category": category,
                    "message": clean_msg,
                    "mode": "paper_demo",
                },
            )
            if 200 <= resp.status_code < 300:
                delivered = True
            else:
                errors.append(f"webhook HTTP {resp.status_code}")
        except Exception as exc:
            errors.append(f"webhook: {redact_text(str(exc))}")
        finally:
            if owns_client:
                client.close()

    cat_norm = category.lower().strip()
    if cat_norm in SINGLE_ACTIVE_DB_ALERT_CATEGORIES and not bypass_rate_limit:
        cutoff = now - timedelta(hours=6)
        existing = session.scalar(
            select(Alert)
            .where(
                Alert.severity == sev,
                Alert.category == category,
                Alert.created_at >= cutoff,
            )
            .order_by(Alert.created_at.desc(), Alert.id.desc())
            .limit(1)
        )
        if existing is not None:
            existing.message = clean_msg
            existing.delivered = delivered
            existing.delivery_error = "; ".join(errors) if errors else None
            existing.created_at = now
            session.commit()
            session.refresh(existing)
            return existing

    alert = Alert(
        severity=sev,
        category=category,
        message=clean_msg,
        delivered=delivered,
        delivery_error="; ".join(errors) if errors else None,
    )
    session.add(alert)
    session.commit()
    session.refresh(alert)
    return alert
