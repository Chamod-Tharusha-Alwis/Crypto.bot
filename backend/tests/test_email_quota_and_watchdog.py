"""Tests for Resend quota protection, alert deduplication/rate-limiting, Resend HTTP status handling,
System Health Warning on Resend errors, and deploy/health_watchdog.sh (including safe .env parsing)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import Alert, SystemLog
from app.observability.alerts import (
    DAILY_NON_CRITICAL_CAP,
    dispatch_alert,
    get_resend_health_status,
    is_real_email_allowed,
    reset_alert_rate_limiter,
    send_resend_email,
)
from app.observability.daily_report import send_daily_summary_email
from app.runtime.preflight import run_system_preflight


def test_real_email_is_hard_blocked_in_pytest_and_local_default(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even when RESEND_API_KEY and ALERT_EMAIL_TO are set, tests and local runs
    MUST NEVER send real outbound emails via Resend."""
    monkeypatch.setenv("RESEND_API_KEY", "re_fake_should_never_hit_network_12345")
    monkeypatch.setenv("ALERT_EMAIL_TO", "operator@example.com")
    get_settings.cache_clear()

    allowed, reason = is_real_email_allowed(has_injected_client=False)
    assert allowed is False
    assert reason and ("pytest" in reason or "DISABLE_EMAIL_DELIVERY" in reason or "EMAIL_ALERTS_ENABLED" in reason)

    with Session(migrated_db) as session:
        alert = dispatch_alert(
            session,
            severity="CRITICAL",
            category="kill_switch",
            message="Test that real network is never called",
            http_client=None,
        )
        assert alert.delivered is False
        assert alert.delivery_error is not None

        daily = send_daily_summary_email(session, http_client=None)
        assert daily["delivered"] is False
        assert daily["delivery_error"] is not None


def test_alert_deduplication_rate_limit_and_critical_quota_reservation(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """1. Repeated safety_filter_pause or identical WARNING alerts are deduplicated within cooldown.
    2. Non-critical alerts stop at DAILY_NON_CRITICAL_CAP so quota is reserved for CRITICAL alerts.
    3. Identical CRITICAL alerts respect 15m cooldown, then send again."""
    monkeypatch.setenv("RESEND_API_KEY", "re_mock_key_quota_test")
    monkeypatch.setenv("ALERT_EMAIL_TO", "operator@example.com")
    get_settings.cache_clear()
    reset_alert_rate_limiter()

    sent_subjects: list[str] = []

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sent_subjects.append(body["subject"])
        return httpx.Response(200, json={"id": f"email_{len(sent_subjects)}"})

    t0 = datetime(2026, 5, 10, 10, 0, tzinfo=timezone.utc)
    with Session(migrated_db) as session:
        with httpx.Client(transport=httpx.MockTransport(_ok_handler)) as mock_http:
            # 1. Repeated safety_filter_pause 30m scans -> only 1 email within 2h cooldown
            a1 = dispatch_alert(
                session, "WARNING", "safety_filter_pause", "PAUSE: FOMC window (scan 1)",
                http_client=mock_http, now_utc=t0,
            )
            a2 = dispatch_alert(
                session, "WARNING", "safety_filter_pause", "PAUSE: FOMC window (scan 2)",
                http_client=mock_http, now_utc=t0 + timedelta(minutes=30),
            )
            assert a1.delivered is True
            assert a2.delivered is False
            assert "suppressed: duplicate" in (a2.delivery_error or "")
            assert len(sent_subjects) == 1

            # 2. Exhaust non-critical daily cap with distinct WARNING alerts
            for i in range(DAILY_NON_CRITICAL_CAP + 5):
                dispatch_alert(
                    session,
                    "WARNING",
                    f"noisy_warning_{i}",
                    f"Distinct warning message number {i} alpha_{chr(65 + (i % 26))}_{i}",
                    http_client=mock_http,
                    now_utc=t0 + timedelta(seconds=i),
                )
            # Total non-critical sent MUST NOT exceed DAILY_NON_CRITICAL_CAP
            health = get_resend_health_status(now_utc=t0)
            assert health["sent_today_non_critical"] == DAILY_NON_CRITICAL_CAP

            # Next WARNING is suppressed (quota reserved for CRITICAL)
            a_capped = dispatch_alert(
                session, "WARNING", "extra_warning", "Should be capped",
                http_client=mock_http, now_utc=t0 + timedelta(minutes=5),
            )
            assert a_capped.delivered is False
            assert "quota reserved for CRITICAL" in (a_capped.delivery_error or "")

            # 3. CRITICAL alert STILL sends immediately using reserved budget!
            c1 = dispatch_alert(
                session, "CRITICAL", "kill_switch", "Kill switch triggered on ALL_MARKET_AI",
                http_client=mock_http, now_utc=t0 + timedelta(minutes=6),
            )
            assert c1.delivered is True

            # Identical CRITICAL 2 minutes later is deduplicated (15m cooldown)
            c2 = dispatch_alert(
                session, "CRITICAL", "kill_switch", "Kill switch triggered on ALL_MARKET_AI",
                http_client=mock_http, now_utc=t0 + timedelta(minutes=8),
            )
            assert c2.delivered is False
            assert "suppressed: duplicate" in (c2.delivery_error or "")

            # After 16 minutes, CRITICAL alert is allowed again
            c3 = dispatch_alert(
                session, "CRITICAL", "kill_switch", "Kill switch triggered on ALL_MARKET_AI",
                http_client=mock_http, now_utc=t0 + timedelta(minutes=22),
            )
            assert c3.delivered is True


def test_resend_429_quota_exceeded_logs_error_never_reports_sent_and_warns_system_health(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP 429 daily_quota_exceeded from Resend MUST:
    - return delivered=False (never report sent)
    - log ERROR to SystemLog
    - pause further non-critical Resend calls for the UTC day
    - turn System Health preflight Check #12 to Warning."""
    monkeypatch.setenv("RESEND_API_KEY", "re_mock_secret_429_test")
    monkeypatch.setenv("ALERT_EMAIL_TO", "operator@example.com")
    monkeypatch.setenv("EMAIL_ALERTS_ENABLED", "true")
    get_settings.cache_clear()
    reset_alert_rate_limiter()

    calls = {"n": 0}

    def _quota_429_handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(
            429,
            json={
                "statusCode": 429,
                "name": "daily_quota_exceeded",
                "message": "You have reached your daily email sending quota.",
            },
        )

    now = datetime.now(timezone.utc)
    with Session(migrated_db) as session:
        with httpx.Client(transport=httpx.MockTransport(_quota_429_handler)) as mock_http:
            alert = dispatch_alert(
                session, "WARNING", "test_429", "First alert hitting 429",
                http_client=mock_http, now_utc=now,
            )
            assert alert.delivered is False
            assert "429" in (alert.delivery_error or "")
            assert "daily_quota_exceeded" in (alert.delivery_error or "")
            assert "re_mock_secret_429_test" not in (alert.delivery_error or "")

            # Subsequent non-critical alert on the same UTC day is suppressed without calling Resend again!
            calls_after_first = calls["n"]
            alert2 = dispatch_alert(
                session, "WARNING", "another_warning", "Second non-critical alert",
                http_client=mock_http, now_utc=now + timedelta(minutes=1),
            )
            assert alert2.delivered is False
            assert calls["n"] == calls_after_first

            # Daily summary also refuses to report delivered=True on HTTP 429
            daily = send_daily_summary_email(session, now_utc=now, http_client=mock_http)
            assert daily["delivered"] is False
            assert "429" in str(daily["delivery_error"] or "")

        # Verify ERROR was logged in SystemLog
        err_logs = list(
            session.scalars(
                select(SystemLog).where(
                    SystemLog.module == "resend_email",
                    SystemLog.level == "ERROR",
                )
            ).all()
        )
        assert len(err_logs) >= 1
        assert "429" in err_logs[-1].message

        # Verify System Health preflight Check #12 turns Warning with 429 detail!
        pf = run_system_preflight(session, skip_external_network=True, now_utc=now)
        email_chk = next(c for c in pf["checks"] if c["id"] == "email")
        assert email_chk["status"] == "Warning"
        assert "429" in email_chk["detail"] or "daily_quota_exceeded" in email_chk["detail"]


def test_health_watchdog_script_safe_env_down_6h_reminder_recovery_and_429_error(tmp_path: Path) -> None:
    """Real bash execution test of deploy/health_watchdog.sh:
    - Safe .env parsing NEVER executes shell commands like $(touch ...)
    - Sends 1 email on UP->DOWN, 0 emails before 6h, 1 reminder at 6h, 1 email on DOWN->UP recovery
    - Checks Resend HTTP status: logs ERROR and never logs 'sent' on HTTP 429."""
    script_candidates = [
        Path(__file__).resolve().parents[2] / "deploy" / "health_watchdog.sh",
        Path("/workspace/deploy/health_watchdog.sh"),
    ]
    script_path = next((p for p in script_candidates if p.is_file()), None)
    if script_path is None or shutil.which("bash") is None or shutil.which("curl") is None:
        pytest.skip("bash, curl, or deploy/health_watchdog.sh not available in this container")

    state = {"health_status": 503, "resend_status": 200, "emails": []}

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(state["health_status"])
            self.end_headers()
            self.wfile.write(b'{"status":"test"}')

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            state["emails"].append(json.loads(raw))
            self.send_response(state["resend_status"])
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if state["resend_status"] == 200:
                self.wfile.write(b'{"id":"wd_email_ok"}')
            else:
                self.wfile.write(b'{"name":"daily_quota_exceeded","message":"quota exceeded"}')

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    try:
        pwn_marker = tmp_path / "should_not_exist"
        env_file = tmp_path / ".env"
        # Malicious shell injection in .env MUST be parsed literally (never executed via source!)
        env_file.write_text(
            f"# comment\n"
            f"RESEND_API_KEY='re_watchdog_test_key'\n"
            f"ALERT_EMAIL_TO=\"ops@example.com\"\n"
            f"EMAIL_ALERTS_ENABLED=true\n"
            f"DOMAIN=$(touch {pwn_marker.as_posix()})\n"
            f"EVIL=$(touch {pwn_marker.as_posix()})\n",
            encoding="utf-8",
        )
        state_file = tmp_path / "watchdog.state"

        def _run_wd(now_epoch: int) -> subprocess.CompletedProcess[str]:
            env = os.environ.copy()
            env.update(
                {
                    "ENV_FILE": str(env_file),
                    "STATE_FILE": str(state_file),
                    "HEALTH_URL": f"http://127.0.0.1:{port}/health",
                    "RESEND_API_URL": f"http://127.0.0.1:{port}/emails",
                    "REMINDER_INTERVAL_SECONDS": "21600",  # 6 hours
                    "NOW_EPOCH": str(now_epoch),
                }
            )
            # Clear inherited keys so script MUST load from env_file safely
            for k in ("RESEND_API_KEY", "ALERT_EMAIL_TO", "EMAIL_ALERTS_ENABLED", "DOMAIN"):
                env.pop(k, None)
            return subprocess.run(
                ["bash", str(script_path)],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )

        base_ts = 1_800_000_000

        # 1. UP -> DOWN: sends 1 DOWN email; safe .env parser did NOT execute $(touch ...)
        r1 = _run_wd(base_ts)
        assert r1.returncode == 1
        assert not pwn_marker.exists(), "SECURITY FAILURE: .env shell command was executed!"
        assert len(state["emails"]) == 1
        assert "CRITICAL" in state["emails"][0]["subject"]
        assert "Resend email sent (HTTP 200)" in r1.stdout

        # 2. Still DOWN after 10 min and 5h59m -> 0 additional emails!
        r2 = _run_wd(base_ts + 600)
        assert r2.returncode == 1
        r3 = _run_wd(base_ts + 21540)
        assert r3.returncode == 1
        assert len(state["emails"]) == 1

        # 3. Still DOWN at 6h00m (21600s) -> sends exactly 1 REMINDER email!
        r4 = _run_wd(base_ts + 21600)
        assert r4.returncode == 1
        assert len(state["emails"]) == 2
        assert "REMINDER" in state["emails"][1]["subject"]

        # 4. Still DOWN 10 min after reminder -> 0 emails!
        r5 = _run_wd(base_ts + 22200)
        assert r5.returncode == 1
        assert len(state["emails"]) == 2

        # 5. DOWN -> UP recovery -> sends exactly 1 RECOVERED email and removes state file!
        state["health_status"] = 200
        r6 = _run_wd(base_ts + 22800)
        assert r6.returncode == 0
        assert len(state["emails"]) == 3
        assert "RECOVERED" in state["emails"][2]["subject"]
        assert not state_file.exists()

        # 6. Stay UP -> 0 emails!
        r7 = _run_wd(base_ts + 23400)
        assert r7.returncode == 0
        assert len(state["emails"]) == 3

        # 7. Resend returns HTTP 429 daily_quota_exceeded -> logs ERROR, NEVER reports "sent"
        state["health_status"] = 500
        state["resend_status"] = 429
        r8 = _run_wd(base_ts + 24000)
        assert r8.returncode == 1
        assert "Resend email sent" not in r8.stdout
        assert "HTTP 429" in r8.stderr
        assert "daily_quota_exceeded" in r8.stderr
    finally:
        server.shutdown()
        server.server_close()
