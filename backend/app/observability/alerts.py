"""Error and risk alert persistence + optional webhook notification (secret-safe)."""

from __future__ import annotations

import httpx
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import Alert
from app.observability.logging import redact_text


def dispatch_alert(
    session: Session,
    severity: str,
    category: str,
    message: str,
    webhook_url: str | None = None,
    http_client: httpx.Client | None = None,
) -> Alert:
    """Persist a redacted alert in PostgreSQL and optionally POST to a configured webhook."""
    clean_msg = redact_text(message)
    url = webhook_url if webhook_url is not None else get_settings().alert_webhook_url

    delivered = False
    delivery_error: str | None = None

    if url:
        owns_client = http_client is None
        client = http_client or httpx.Client(timeout=8.0)
        try:
            resp = client.post(
                url,
                json={
                    "severity": severity.upper(),
                    "category": category,
                    "message": clean_msg,
                    "mode": "paper_demo",
                },
            )
            resp.raise_for_status()
            delivered = True
        except Exception as exc:
            delivery_error = redact_text(str(exc))
        finally:
            if owns_client:
                client.close()

    alert = Alert(
        severity=severity.upper(),
        category=category,
        message=clean_msg,
        delivered=delivered,
        delivery_error=delivery_error,
    )
    session.add(alert)
    session.commit()
    session.refresh(alert)
    return alert
