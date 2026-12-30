# AegisQuant v1.0 — All-Coin USDT-M Futures AI Platform (Demo-First + Gated Real Account OFF by Default)

> **DEMO-FIRST ARCHITECTURE.**
> Demo bots run exclusively against `demo-fapi.binance.com`, `demo-api.binance.com`, and MT5 Demo.
> The **Real Account is OFF by default** (`REAL_ACCOUNT_ENABLED=false`, `$100` hard capital cap, max `2` open trades, withdrawal-enabled keys strictly refused, requires approved model + 90 days of profitable demo history after costs + explicit operator confirmation). Never commit `.env`.

## Architecture & Safety Guarantees

- **Stack**: Python 3.12 (FastAPI + SQLAlchemy + Alembic + LightGBM + CCXT + APScheduler), React + TypeScript + TradingView `lightweight-charts` v5 (Vite + Nginx / Caddy), PostgreSQL 16, Docker Compose.
- **Separated Markets & Environments** (`account_env` separates `demo` vs `real`; `market_type` separates `usdtm_futures`, `spot`, and `mt5_demo`):
  - `ALL_MARKET_AI` (Primary) — **Two-Stage All-Coin USDT-M Futures AI**: screens all active perpetuals on `demo-fapi.binance.com`, excludes `POSITION_RISK_CONTROL`, new listings (`<30d`), thin volume (`<$5M`), and wide spreads (`>15 bps`), scores top-40 shortlisted coins with a universal 16-feature scale-free LightGBM model.
  - `BTCUSDT` Futures (`usdtm_futures`), `BTCUSDT` Spot (`spot`, 1x long-only), `XAUUSD` (`mt5_demo` via [DemoBridgeEA.mq5](mql5_ea/DemoBridgeEA.mq5)), and `SCANNER_TOP30`.
- **AegisQuant v1.0 Auto Run**:
  - **30-Minute Closed-Candle Cycle** (`:01` and `:31` UTC): auto-collects and auto-fills missing closed `30m` UTC candles, autonomously closes open trades hitting SL / TP / time limit (`max_hold_until`), runs the Market Safety Filter (`TRADE` / `REDUCE` / `PAUSE`), and scores/executes running bots. Supports `30m` backtests with fees, spread, slippage, and 8h funding.
  - **Daily Retraining** (`00:15 UTC`): retrains the universal `30m` cross-coin LightGBM model on purged walk-forward folds and replaces the active model **only** if it beats the active model on unseen OOS data after all costs.
  - **Restart Recovery**: `startup_reconcile()` runs on FastAPI startup to reconcile exchange positions and re-attach or fail-close missing stop-losses.
  - **Execution Modes**: bots start `STOPPED` in `signal_only`. **`Experimental Demo Auto`** (`experimental_demo_auto`, DEMO ONLY) allows autonomous demo trading before a model is approved while keeping every risk lock active. Standard `auto_demo` requires `approved_for_auto=True`.
  - **Simulated Capital `$100` & Min-Order Risk Skip**: default simulated demo capital is `$100`. Coins whose minimum exchange order breaks the configured risk-per-trade limit (<= 1%) are skipped automatically — never oversized.
- **Trading Settings & Dynamic Leverage (`1–20x`)**:
  - User sets min/max leverage (`1–20x`), risk/trade (`<= 1%`), daily loss (`<= 3%`), total open risk (`<= 3%`), open trades (`1–5`), direction (`both`/`long_only`/`short_only`), coin whitelist/blacklist, AI thresholds, and SL/TP/time-limit rules (applies to **new trades only**; presets: Conservative default, Balanced, Aggressive; live safety preview; immutable DB audit history).
  - **Safety Limits Always Win**: per-coin leverage is bounded by exchange brackets, pre-liquidation SL ceiling, ATR% volatility tier, and `REDUCE -> 1x`. If safe leverage is below user minimum, the trade is **SKIPPED** (never raised). Leverage never increases dollar risk.
- **Real Account (OFF by Default)**:
  - Strictly separated API keys (`BINANCE_REAL_API_KEY` / `BINANCE_REAL_API_SECRET`) and PostgreSQL `account_env='real'` records.
  - Cannot be enabled unless ALL 6 gates pass: `REAL_ACCOUNT_ENABLED=true`, dedicated separate keys, `/sapi/v1/account/apiRestrictions` verifies **`enableWithdrawals=False`** (keys allowing withdrawals are hard-refused), active approved model, **>= 90 days (3 months) of profitable demo trades after all costs**, and explicit operator confirmation (`ENABLE REAL ACCOUNT MAX 100 USD`).
  - Hard PostgreSQL + Python caps: **`$100` capital cap**, `20x` max leverage, `1%` risk/trade (`$1`), `3%` daily loss (`$3` -> real kill switch), **max `2` open trades**, isolated margin, mandatory fail-close exchange stop-loss, and dedicated Real Kill Switch.
- **Alerts & Observability**: Resend HTTPS API (`RESEND_API_KEY`, `ALERT_EMAIL_TO=chamodtharusha13@gmail.com`) daily 20:00 `Asia/Colombo` summary + instant critical alerts. All demo & real secrets are redacted from logs and alerts.

## 1. Local Setup (Docker Compose)

Copy `.env.example` to `.env` (`.env` is gitignored — **never commit `.env`**):

```powershell
Copy-Item .env.example .env
```

Set demo-only values in `.env`:
- `POSTGRES_PASSWORD` & `DATABASE_URL`
- `BINANCE_DEMO_API_KEY`, `BINANCE_DEMO_API_SECRET` (from Binance Demo Trading ONLY)
- `JWT_SECRET_KEY`, `ADMIN_USERNAME`, `ADMIN_PASSWORD`
- `MT5_EA_BRIDGE_TOKEN`
- `RESEND_API_KEY`, `ALERT_EMAIL_TO=chamodtharusha13@gmail.com`

Start the full local stack:

```powershell
docker compose up -d --build
```

- Dashboard: `http://localhost:3000`
- Backend API & `/health`: `http://localhost:8000/health`

## 2. Ubuntu ARM64 Self-Hosted Production (Caddy Auto-HTTPS)

Deploy on an Ubuntu ARM64 (`aarch64`) server for **`https://trade.chamodtharusha.com.lk`** using [docker-compose.prod.yml](docker-compose.prod.yml) and [deploy/Caddyfile](deploy/Caddyfile):

- **Exposed ports**: ONLY `80` and `443` via Caddy (automatic Let's Encrypt TLS). PostgreSQL, FastAPI backend, frontend, and `db-backup` remain strictly private on `internal_net`.
- **Auto-restart**: `restart: unless-stopped` on every container + Docker healthchecks.
- **Daily Email Summary**: sent automatically at **20:00 Asia/Colombo** via Resend HTTPS API (`RESEND_API_KEY`, `ALERT_EMAIL_TO=chamodtharusha13@gmail.com`), even with 0 trades; instant alerts for errors and kill switch.
- **Daily DB Backup**: `db-backup` runs `pg_dump` daily at `02:00 UTC` into `./backups/` with SHA-256 checksums and 14-day retention; restore with `deploy/backup/restore.sh`.
- **MT5 EA**: configure `InpBackendBaseUrl=https://trade.chamodtharusha.com.lk` and whitelist `https://trade.chamodtharusha.com.lk` in MT5 `Tools -> Options -> Expert Advisors -> Allow WebRequest`.

## 2b. Cloud Alternative: Render (Backend + Postgres) & Vercel (Frontend)

### Render (Backend + Managed PostgreSQL + Migrations)
This repository includes [render.yaml](render.yaml). On Render, choose **New -> Blueprint** and connect your repo (or create the Postgres DB + Docker Web Service manually):

- **Database**: Render PostgreSQL (`trading-bot-db`, database `trading_bot`, user `trader`)
- **Web Service**:
  - **Runtime**: `Docker`
  - **Root Directory**: `backend`
  - **Dockerfile Path**: `./Dockerfile` (automatically runs `alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}`; `postgres://` URLs from Render are normalized to `postgresql+psycopg://` automatically)
  - **Health Check Path**: `/health`
- **Required Render Environment Variables**:
  - `TRADING_MODE=paper_demo`
  - `DEFAULT_TIMEFRAME=1h`
  - `BINANCE_MARKET_TYPE=usdtm_futures`
  - `BINANCE_FUTURES_LEVERAGE=2`
  - `BINANCE_FUTURES_MARGIN_MODE=isolated`
  - `BINANCE_FUTURES_POSITION_MODE=one_way`
  - `DATABASE_URL` = linked from Render PostgreSQL `connectionString`
  - `CORS_ALLOW_ORIGINS=https://<your-vercel-app>.vercel.app`
  - `ALERT_EMAIL_TO=chamodtharusha13@gmail.com`
  - `ALERT_EMAIL_FROM=Trading Bot Demo <onboarding@resend.dev>`
  - `RESEND_API_KEY` = *(secret from Resend dashboard)*
  - `ADMIN_USERNAME=admin`
  - `ADMIN_PASSWORD` = *(strong secret password)*
  - `JWT_SECRET_KEY` = *(generated 64-char random hex)*
  - `MT5_EA_BRIDGE_TOKEN` = *(random shared secret for MQL5 EA)*
  - `BINANCE_DEMO_API_KEY` & `BINANCE_DEMO_API_SECRET` = *(Binance Demo keys only)*

### Vercel (Frontend + API Routing to Render)
This repository includes [frontend/vercel.json](frontend/vercel.json):

- **Root Directory**: `frontend`
- **Framework Preset**: `Vite`
- **Build Command**: `npm run build`
- **Output Directory**: `dist`
- **API Routing**:
  - Update the Render backend hostname inside `frontend/vercel.json` (`destination: "https://<your-render-service>.onrender.com/api/:path*"` and `/health`), **OR** set Vercel Environment Variable `VITE_API_BASE_URL=https://<your-render-service>.onrender.com` (and set `CORS_ALLOW_ORIGINS` on Render to your Vercel URL).

## 3. MetaTrader 5 Demo MQL5 Expert Advisor Setup (`XAUUSD`)

Uses [mql5_ea/DemoBridgeEA.mq5](mql5_ea/DemoBridgeEA.mq5) (pure MQL5 `WebRequest`, zero Windows DLLs, demo accounts only):

1. Log in to a **MetaTrader 5 DEMO account** (`ACCOUNT_TRADE_MODE_DEMO`). The EA immediately removes itself on real or contest accounts.
2. Open **File -> Open Data Folder** and copy `mql5_ea\DemoBridgeEA.mq5` to `MQL5\Experts\DemoBridgeEA.mq5`.
3. Open **MetaEditor (`F4`)**, open `DemoBridgeEA.mq5`, and press **Compile (`F7`)**.
4. In MT5, go to **Tools -> Options -> Expert Advisors**:
   - Enable **Allow algorithmic trading**.
   - Enable **Allow WebRequest for listed URL** and add your backend URL:
     - Cloud (Render): `https://<your-render-service>.onrender.com`
     - Local Docker: `http://127.0.0.1:8000`
5. Attach `DemoBridgeEA` to an **`XAUUSD` H1** chart:
   - `InpBackendBaseUrl`: your Render `https://...` URL (or `http://127.0.0.1:8000`)
   - `InpBridgeToken`: exact value of `MT5_EA_BRIDGE_TOKEN`
   - `InpSymbol`: `XAUUSD` (or broker's gold symbol)
   - `InpTF`: `PERIOD_H1`

## 4. Running All PostgreSQL Tests

```powershell
docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d postgres -tc "SELECT 1 FROM pg_database WHERE datname='\''trading_bot_test'\''" | grep -q 1 || psql -U "$POSTGRES_USER" -d postgres -c "CREATE DATABASE trading_bot_test;"'
docker compose run --rm --no-deps backend sh -c 'export TEST_DATABASE_URL="${DATABASE_URL%/*}/trading_bot_test"; pytest -v'
```

## 5. Honest Performance & Safety Note

- Out-of-sample backtests include fees, spread, slippage, 8h funding, and isolated liquidation. Poor or negative OOS performance is reported verbatim and blocks automatic model promotion.
- Live exchange universe APIs (`demo-fapi.binance.com`) only list currently active contracts; while the portfolio backtester enforces point-in-time history/volume selection to eliminate look-ahead bias, true multi-year delisted-coin survivorship elimination requires an external archive of delisted perpetuals.
