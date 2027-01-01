# AegisQuant / TradePilot — Production Codebase & Security Audit

**Audit Date:** 2027-01-01  
**Baseline Commit:** `d12af67` (12 live QA fixes, 119 PostgreSQL tests passing; pushed to `origin/main`, pending live server deploy)  
**Scope:** Backend (`backend/app`), Frontend (`frontend/src`), Infrastructure (`docker-compose*.yml`, `deploy/`), Database (`alembic/`), Git History, Dependencies.

---

## 1. Confirmation of Commit `d12af67` Fixes
Verified present in the working tree at `HEAD` (`d12af67`):
- `backend/app/api/auth.py`: Sliding-window login rate limiter (5 failures / 60s -> HTTP 429).
- `backend/app/retraining/service.py`: Unified walk-forward OOS metrics, `sharpe` normalization, audit gate blocking negative/flagged single-symbol models (`BTCUSDT` spot) from `ACTIVE`.
- `backend/app/risk/real_account.py` & `backend/app/api/performance.py`: `is_model_valid_for_active` enforced on Real Account `APPROVED MODEL` gate & Tab 4 `AI Model Performance`; all closed demo trades counted (`pnl` NULL safe).
- `backend/app/runtime/reconciler.py`: Realized `pnl` & `pnl_pct` persisted on fail-close.
- `backend/app/execution/binance_demo.py`: `-4067` one-way verification (still blocks hedge mode).
- `backend/app/api/live_market.py` & `backend/app/api/dashboard.py`: Unified closed-trade drawdown curve (`1.25%`) & core bot list filter.
- `frontend/src/{App.tsx,api.ts,components/TradingSettingsPage.tsx,styles.css}`: Login error detail passthrough, `!getAuthToken()` init eliminating logged-out 401 burst, UTC timestamps, `Reset Draft` abort/reset, responsive mobile/desktop CSS.

**Git History Secret Scan:** **CLEAN** — `git log --all --full-history -- .env *.pem *.key` returned zero matches; no live API keys or passwords found in git history.

---

## 2. Findings Ranked by Severity

### CRITICAL
1. **Spoofable `X-Forwarded-For` in Login Rate Limiter & Weak Default JWT Secret**
   - `backend/app/api/auth.py`: `_client_rate_key` trusts raw `X-Forwarded-For` unconditionally, allowing brute-force bypass by rotating headers. Also, rate-limit only keys by IP (not `(ip, username)` / per-username lock).
   - `backend/app/config.py:86`: `jwt_secret_key` defaults to `"dev-only-override-in-env"` with no minimum-entropy validation in non-test runs.
   - **Fix (Phase 2):** Rate-limit by BOTH direct peer/trusted-proxy IP AND username; enforce minimum JWT secret length/warning; add `jti` / token revocation (`revoked_tokens` or per-user `token_version`) so logout & password reset immediately invalidate active JWTs.

2. **Real-Money Key Acceptance Surface Must Stay Permanently Disabled**
   - `backend/app/config.py` & `backend/app/risk/real_account.py`: Exposes `POST /api/real-account/enable` and real key env vars. Per Master Prompt v2 Rule 0 (*"Demo only. Real mode stays OFF. Never accept, store or use real-money API keys"*), real-money key storage/acceptance must remain hard-refused in all user-facing flows.
   - **Fix (Phase 2 & 10):** Reject any attempt to store or enable real-money keys; enforce demo-only allowlist across all user exchange key connections.

3. **Training Data Sourced from Binance Demo Testnet Instead of Real Public Market History**
   - `backend/app/collector/binance_public.py` & `backend/app/scanner/all_coin.py`: Historical candles for model training/backtesting are pulled from `demo-fapi.binance.com`, whose testnet orderbooks have synthetic flash-crash spikes and thin-book glitches (causing distorted OOS metrics and false rejections).
   - **Fix (Phase 7):** Fetch historical OHLCV/funding for training & backtesting from **real public Binance market data** (`data-api.binance.vision` / public market endpoints — read-only, zero keys), while keeping ALL execution strictly locked to `demo-fapi.binance.com` / `demo-api.binance.com`.

---

### HIGH
4. **Bot Clutter Root Cause (`96` Rows in `bot_state`)**
   - `backend/app/risk/engine.py:217`: `RiskEngine.evaluate()` calls `get_or_create_bot_state(session, sym, intent.market_type)` for every individual coin scanned by `ALL_MARKET_AI`, inserting permanent rows (`TURBOUSDT`, `REZUSDT`, `ZECUSDT`, etc.) into `bot_state`. `d12af67` hid them in `dashboard.py`, but the table still accumulates stale rows on every scan.
   - **Fix (Phase 4):** Decouple per-coin risk checks from `bot_state` (pass `bot_symbol` / read owner bot's kill switch + internal per-coin state without creating `BotState` rows) and add an Alembic migration cleaning stale non-core rows safely.

5. **Race Condition on `MAX_OPEN_TRADES` & Single-Position Limit Across Bots**
   - `backend/app/scanner/all_coin.py` & `backend/app/risk/engine.py`: Concurrent 30m/1h cycles or manual test-demo-trade check open trade count without a database transaction lock, risking opening > `max_open_trades` simultaneously.
   - **Fix (Phase 4):** Acquire a PostgreSQL transaction-scoped advisory lock (`pg_advisory_xact_lock`) inside risk/execution entry paths, and raise configurable `max_open_trades` to default `10` / hard cap `10` while keeping total open risk `<= 3%` and adding same-direction altcoin correlation/cluster caps.

6. **Missing FastAPI & Nginx Security Headers + Overly Permissive CORS Methods/Headers**
   - `backend/app/main.py`: No security headers middleware (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Permissions-Policy`, `Content-Security-Policy`); CORS uses `allow_methods=["*"]` and `allow_headers=["*"]`.
   - `frontend/nginx.conf`: Missing security headers & `X-Forwarded-Proto` header; dev `docker-compose.yml` binds ports on `0.0.0.0` instead of `127.0.0.1`.
   - **Fix (Phase 2):** Add FastAPI security headers middleware, restrict CORS methods/headers explicitly, harden `frontend/nginx.conf` & `deploy/Caddyfile` CSP, bind dev `docker-compose.yml` ports to `127.0.0.1`, and rate-limit `/api/mt5-ea/*`.

7. **No Automated Backup/Restore Verification Test**
   - `deploy/backup/backup.sh` and `deploy/backup/restore.sh` exist, but restore integrity is not verified in automated tests.
   - **Fix (Phase 2):** Add an automated PostgreSQL dump + SHA-256 + restore-to-clean-DB verification test (plus backup steps in `DEPLOY.md`).

8. **Monolithic 1,929-Line Single-Screen Frontend (`frontend/src/App.tsx`)**
   - No client-side router, no Light/Dark theme system, no mobile bottom navigation, repeated banners/prose, no reusable sortable/paginated tables, and all 6 tabs live in one massive component.
   - **Fix (Phase 3):** Rebuild frontend cleanly with `react-router-dom`, 9 focused pages, shared design tokens & DataTable component, system-aware Dark/Light theme synced with TradingView charts, and 390px mobile bottom nav.

---

### MEDIUM
9. **Slow Queries & Unbounded Full-Table Scans**
   - `backend/app/api/dashboard.py:242`: `select(ModelVersion)` loads **every** `ModelVersion` row (including huge JSON blobs) on every 20-second poll!
   - Missing composite indexes on `trades(account_env, status, opened_at)` and `scanner_signals(scan_batch_id, created_at)` cause sequential scans as history grows.
   - **Fix (Phase 2/4/5):** Scope `model_map` strictly to referenced `active_model_id`s; add composite indexes via Alembic migration.

10. **Duplicated Business Logic Across Services**
    - Realized drawdown curve calculation duplicated in `performance.py`, `live_market.py`, and `dashboard.py`.
    - `is_model_valid_for_active` called with duplicated `expected_timeframe` logic in `dashboard.py`, `real_account.py`, and `performance.py`.
    - **Fix (Phase 4/5):** Consolidate shared drawdown & model-validity helpers into one canonical utility module.

11. **Missing Early-Exit Risk Management, Strategy Lab, External Signal Inbox, Preflight Health Gate & Multi-User Isolation**
    - Currently single-admin only (`users` table has no tenant foreign keys), no preflight entry blocker on critical system faults, no early-exit engine, single ML strategy only, and no external signal parser/tracker.
    - **Fix (Phases 5–9):** Implement cleanly in order per Master Prompt v2 Section 12.

---

### LOW
12. **Dead / Overlapping Legacy Code**
    - `backend/app/scanner/service.py` (`SCANNER_TOP30` legacy path) partially overlaps `backend/app/scanner/all_coin.py`.
    - `weekly_model_retraining` cron overlaps `daily_model_retraining` for single-symbol bots.
    - `AEGISQUANT_MASTER_PROMPT.md` sits in repo root (documentation-only artifact).
    - **Fix:** Keep backward-compatible imports for existing tests while unifying active runtime paths cleanly.

13. **Dependency Hygiene**
    - `backend/pyproject.toml` uses lower bounds (`>=`) without upper bounds or security audit check; `starlette.testclient` emits `httpx2` deprecation warning in pytest.
    - **Fix (Phase 2):** Audit installed Python/npm packages (`pip list` / `npm audit`) and pin/add required security packages (`cryptography`, `pyotp`) cleanly.
