"""Error and risk alert persistence + Resend HTTPS Email API + optional webhook (secret-safe)."""

from __future__ import annotations

import httpx
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import Alert
from app.observability.logging import redact_text

RESEND_EMAILS_URL = "https://api.resend.com/emails"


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
) -> Alert:
    """Persist a redacted alert in PostgreSQL and deliver via Resend HTTPS API and/or webhook."""
    settings = get_settings()
    clean_msg = redact_text(message)
    sev = severity.upper().strip()

    api_key = resend_api_key if resend_api_key is not None else settings.resend_api_key
    recipient = email_to if email_to is not None else settings.alert_email_to
    sender = email_from if email_from is not None else settings.alert_email_from
    wh_url = webhook_url if webhook_url is not None else settings.alert_webhook_url

    delivered = False
    errors: list[str] = []

    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=10.0)
    try:
        # 1. Resend HTTPS Email API
        if api_key and recipient:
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
                        "subject": f"[DEMO TRADING BOT][{sev}] {category}",
                        "text": (
                            f"Mode: PAPER/DEMO ONLY (real money disabled)\n"
                            f"Severity: {sev}\n"
                            f"Category: {category}\n\n"
                            f"{clean_msg}\n"
                        ),
                    },
                )
                resp.raise_for_status()
                delivered = True
            except Exception as exc:
                errors.append(f"resend: {redact_text(str(exc))}")

        # 2. Optional webhook delivery
        if wh_url:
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
                resp.raise_for_status()
                delivered = True
            except Exception as exc:
                errors.append(f"webhook: {redact_text(str(exc))}")
    finally:
        if owns_client:
            client.close()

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
