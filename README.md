# BTCUSDT, XAUUSD & Multi-Coin Futures Algorithmic Trading Platform (DEMO / PAPER ONLY)

> **HARD SAFETY LOCK — PAPER / DEMO ONLY.**
> Real-money trading is structurally disabled in code, configuration, PostgreSQL check constraints, CCXT host allowlists, and the local MQL5 Expert Advisor. Never place live/mainnet credentials in `.env`, Render, or Vercel.

## Architecture & Safety Guarantees

- **Stack**: Python 3.12 (FastAPI + SQLAlchemy + Alembic + LightGBM + CCXT + APScheduler), React + TypeScript (Vite + Nginx / Vercel), PostgreSQL 16, Docker Compose.
- **Separated Markets** (`market_type` strictly isolated across candles, models, equity snapshots, trades, and bot state):
  - `BTCUSDT` — **USDT-M Perpetual Futures (`usdtm_futures`, default)**: isolated margin, one-way mode, long & short, default `2x` leverage, hard max `3x`.
  - `BTCUSDT` — **Spot (`spot`, optional)**: long-only, no leverage (`1x`, `cash` margin).
  - `XAUUSD` — **MetaTrader 5 Demo (`mt5_demo`)**: local MQL5 Expert Advisor ([DemoBridgeEA.mq5](mql5_ea/DemoBridgeEA.mq5)), strictly locked to `ACCOUNT_TRADE_MODE_DEMO`.
  - `SCANNER_TOP30` — **Multi-Coin USDT-M Futures Scanner (`usdtm_futures`)**: top 30 perpetuals by 24h volume (excluding new listings `< 90d` and wide spreads `> 10 bps`), ranked by expected return net of fees/spread/slippage/funding above a minimum edge (`no trade` is valid).
- **Non-Overridable Safety & Risk Rules**:
  - CCXT calls `enable_demo_trading(True)` (never `set_sandbox_mode`) and allowlists **only** `demo-fapi.binance.com` and `demo-api.binance.com`. Mainnet hosts are blocked.
  - **Bots start STOPPED** (`running=False`) and default to **`signal_only`** mode. Switching to `auto_demo` is blocked (`409 Conflict`) unless an active model has `approved_for_auto=True`.
  - **Portfolio & Per-Trade Risk**: max **5 open trades**, strictly **1 per coin**, **<= 1% risk per trade** (leverage never increases dollar risk), **<= 3% total open risk**, **3% UTC daily loss limit** (trips persistent PostgreSQL kill switch), and **correlation cap** blocking stacked correlated exposure.
  - **Exits & Fail-Close**: exchange-side stop-loss placed well before isolated liquidation price (fail-close closes position immediately if SL fails), take-profit, and time-limit exit before re-scanning.
  - **Zero Look-Ahead & Anti-Survivorship**: closed UTC candles only, causal indicators (prefix-invariance verified), point-in-time historical universe selection, purged chronological walk-forward splits, and honest baseline comparisons.
  - **Alerts**: Resend HTTPS API (`RESEND_API_KEY`, `ALERT_EMAIL_TO`) + optional webhook + dashboard **Send Test Alert** button. Secrets are redacted from all logs and alerts.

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
