# AegisQuant Security & Production Readiness Review (`SECURITY_REVIEW.md`)

- **Scope:** Master Prompt v3 — Section 5 (Binance Demo Only; `REAL_MONEY_ENABLED=False`).

## 1. Security Checklist

| Area | Status | Evidence / Notes |
|---|---|---|
| Authentication & Sessions | **PASSED** | Argon2id password hashing, HS256 JWT (12h expiry) with `jti` revocation on logout and `token_version` revocation on password reset/change. Tested in `test_phase9_multiuser.py` & `test_v3_sec5_production_readiness.py`. |
| Authenticated Password Change | **PASSED** | `POST /api/auth/change-password` requires current password, enforces >=10 chars, increments `token_version` (immediately revoking all older JWTs), logs `AuditLog`, UI in `SettingsPage.tsx`. |
| 2FA (TOTP) | **PASSED** | `pyotp` TOTP setup/enable/login enforcement; TOTP secret encrypted at rest with Fernet (`CREDENTIALS_MASTER_KEY`). |
| Registration & Admin Approval | **PASSED** | New registrants require email verification AND admin approval before login (`POST /api/admin/users/{id}/approve`). |
| Per-User Isolation (IDOR) | **PASSED** | User-scoped queries, encrypted per-user demo keys never returned to browser, withdrawal-enabled keys rejected, cross-user access blocked (verified in `test_phase9_multiuser.py`). |
| Rate Limits | **PASSED** | Sliding-window failed-login rate limiter per IP + per username (`5` failures / `60s` -> HTTP 429). |
| Security Headers | **PASSED** | `deploy/Caddyfile` enforces HSTS, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy`, `Permissions-Policy`, strict CSP, strips `Server` header. |
| Secret Redaction in Logs/Errors | **PASSED** | `redact_text()` scrubs configured secrets PLUS regex patterns (`apiKey=`, `secret=`, `token=`, `password=`, `Bearer ...`). |
| Secrets in Git History | **PASSED** | `.env` is gitignored, `git ls-files .env` is empty, `git log --all -- .env` is empty. |
| Exposed Docker Ports | **PASSED** | `docker-compose.prod.yml` exposes ONLY `80/tcp`, `443/tcp`, `443/udp` via Caddy; PostgreSQL, FastAPI, Frontend, and `db-backup` stay private on `internal_net`. |
| Frontend Dependency Audit (`npm audit --omit=dev`) | **PASSED** | Upgraded `react-router-dom` from `6.x` to `^7.18.8` (resolving 4 high/moderate advisories) and committed `package-lock.json`. |
| Backend Dependency Audit (`pip-audit`) | **PARTIAL (upstream wait)** | Upgraded `pip` to `>=26.3` in `backend/Dockerfile` (resolving all 12 `pip` advisories). `lightgbm 4.7.0` has `CVE-2026-92786` with **no upstream fix version published on PyPI yet**; mitigated by loading ONLY locally trained artifacts from `/app/artifacts` (never untrusted uploaded model files). |

## 2. Reliability, Backups, CI & Alerts

| Area | Status | Evidence / Notes |
|---|---|---|
| Restart Mid-Order / Reconciliation | **PASSED** | `startup_reconcile()` imports open exchange positions + `sl_protection_watchdog_1m` verifies/restores missing SLs or fail-closes. |
| Exchange Timeout Handling | **PASSED** | Timeouts return clean `degraded=True` with redacted message; never crash endpoints. |
| Duplicate Orders (Idempotency) | **PASSED** | Deterministic `client_order_id` dedup in `BinanceDemoExecutor.execute()` returns existing trade without re-submitting. |
| Partial Fills | **PASSED** | Stop-loss and take-profit orders use actual `filled_qty`, never larger requested quantity. |
| Clock Drift | **PASSED** | `run_system_preflight()` flags drift `>4000 ms` as `Failed` (`critical=True`) and blocks new entries. |
| WebSocket Reconnect | **PASSED** | `LiveChart.tsx` reconnects with fallback 2s polling and marks feed `STALE` after >15s without ticks. |
| Disk & Log Rotation | **PASSED** | `docker-compose.prod.yml` enforces `json-file` log rotation (`max-size: 10m`, `max-file: 5`) on all services; `preflight.py` checks disk space. |
| Backups + Off-Server + Fresh-DB Restore | **PASSED (local restore verified); NOT VERIFIED (live AWS off-server bucket)** | `deploy/backup/backup.sh` supports `OFFSITE_S3_URI` / `OFFSITE_RCLONE_REMOTE`; `deploy/backup/backup_secrets_offsite.sh` documents GPG AES-256 off-server backup of `.env` + `CREDENTIALS_MASTER_KEY`; tested `pg_dump` -> `sha256sum` -> `pg_restore` into fresh `trading_bot_restore_verify` DB (`0015_v3_hardening`, 22 tables). Live S3/rclone remote must be configured by operator on the Ubuntu host. |
| Rollback Procedure (`DEPLOY.md`) | **PASSED** | Fixed to verify checksum, take pre-rollback safety dump, recreate fresh DB cleanly, restore with `--exit-on-error`, rebuild commit, and verify `alembic current` + `/health`. |
| CI Pipeline | **PASSED (workflow committed); NOT VERIFIED (remote GitHub runner until push)** | `.github/workflows/ci.yml` runs secret check, PostgreSQL 16 `alembic upgrade head` + `pytest -q`, and frontend `npm run build` on every push/PR. |
| Critical Alerts | **PASSED** | Resend alerts wired for unprotected positions (`sl_watchdog.py`), failed scheduler jobs (`scheduler.py`), daily loss limit (`risk/engine.py`), and backend-down external watchdog (`deploy/health_watchdog.sh`). |
