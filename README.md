# BTCUSDT & XAUUSD Algorithmic Trading Platform (DEMO / PAPER ONLY)

> **HARD SAFETY LOCK — PAPER / DEMO ONLY.**
> Real-money trading is structurally disabled in code, configuration, PostgreSQL check constraints, CCXT host allowlists, and the local MQL5 Expert Advisor. Never place live/mainnet credentials in `.env`.

## Architecture

- **Stack**: Python 3.12 (FastAPI + SQLAlchemy + Alembic + LightGBM + CCXT + APScheduler), React + TypeScript (Vite + Nginx), PostgreSQL 16, Docker Compose.
- **Separated Markets** (`market_type` isolated across candles, models, equity snapshots, trades, and bot state):
  - `BTCUSDT` — **USDT-M Perpetual Futures (`usdtm_futures`, default)**: isolated margin, one-way mode, long & short, default `2x` leverage, hard max `3x` leverage.
  - `BTCUSDT` — **Spot (`spot`, optional)**: long-only, no leverage (`1x`, `cash` margin).
  - `XAUUSD` — **MetaTrader 5 Demo (`mt5_demo`)**: local MQL5 Expert Advisor (`mql5_ea/DemoBridgeEA.mq5`), strictly locked to `ACCOUNT_TRADE_MODE_DEMO`.
- **Non-Overridable Safety & Risk Rules**:
  - CCXT calls `enable_demo_trading(True)` (never `set_sandbox_mode`) and allowlists **only** `demo-fapi.binance.com` and `demo-api.binance.com`. All mainnet hosts (`api.binance.com`, `fapi.binance.com`, `dapi.binance.com`, etc.) are blocked.
  - **1% max risk per trade** — leverage never increases dollar risk (`qty = (0.01 * equity) / |entry - stop_loss|`).
  - **3% UTC daily loss limit** (realized + unrealized) — trips a persistent PostgreSQL kill switch.
  - **Exchange-side Stop-Loss** placed well before isolated liquidation price, with **fail-close**: if stop-loss order placement fails or cannot be confirmed, the open position is immediately closed.
  - **Zero Look-Ahead Bias**: closed UTC candles only, strictly causal indicators (verified by prefix-invariance tests), next-bar open execution with fees/spread/slippage/8h funding/liquidation, and purged chronological walk-forward validation.
  - **Weekly Retraining & Rollback**: Sunday 01:00 UTC job promotes a candidate LightGBM model **only** if it beats the active champion on strictly unseen holdout data; supports atomic rollback to retired versions.

## 1. Environment Setup (`.env`)

Copy `.env.example` to `.env` (`.env` is gitignored — **never commit `.env`**):

```powershell
Copy-Item .env.example .env
```

Fill in `.env` with **DEMO-ONLY** credentials:

1. **PostgreSQL**: set `POSTGRES_PASSWORD` and matching `DATABASE_URL`.
2. **Binance Demo Trading API**:
   - Create Demo Trading API keys on Binance Demo (`demo.binance.com` -> API Management for `demo-fapi.binance.com` / `demo-api.binance.com`).
   - Put them in `BINANCE_DEMO_API_KEY` and `BINANCE_DEMO_API_SECRET`. Never use mainnet keys.
3. **Dashboard Login & JWT**:
   - Generate a random 64-char hex `JWT_SECRET_KEY` (e.g. `python -c "import secrets; print(secrets.token_hex(32))"`).
   - Set `ADMIN_USERNAME` and a strong `ADMIN_PASSWORD`.
4. **MQL5 EA Bridge Token**:
   - Generate a random secret for `MT5_EA_BRIDGE_TOKEN` (used only over `127.0.0.1` between MT5 and FastAPI).
5. **Optional Webhook Alerts**:
   - Set `ALERT_WEBHOOK_URL` (Discord/Slack/custom webhook) for kill-switch, rollback, and unhandled error alerts.

## 2. Run with Docker Compose

```powershell
docker compose up -d --build
```

Services:
- **React Dashboard**: `http://localhost:3000` (proxies `/api` and `/health` to backend)
- **FastAPI Backend**: `http://localhost:8000` (`GET /health` verifies locked `paper_demo` config)
- **PostgreSQL 16**: `localhost:5432`

## 3. MetaTrader 5 Demo MQL5 Expert Advisor Setup (`XAUUSD`)

This platform uses a local MQL5 EA ([DemoBridgeEA.mq5](mql5_ea/DemoBridgeEA.mq5)) instead of the Python `MetaTrader5` package so it requires zero Windows native Python DLLs.

1. Open **MetaTrader 5** logged into a **DEMO account** (`ACCOUNT_TRADE_MODE_DEMO`). The EA will immediately refuse and unload itself on any real or contest account.
2. In MT5, open **File -> Open Data Folder** and copy `mql5_ea\DemoBridgeEA.mq5` into `MQL5\Experts\DemoBridgeEA.mq5`.
3. Open **MetaEditor** (`F4`), open `DemoBridgeEA.mq5`, and press **Compile** (`F7`) to verify zero errors.
4. In MT5, go to **Tools -> Options -> Expert Advisors**:
   - Enable **Allow algorithmic trading**.
   - Enable **Allow WebRequest for listed URL** and add: `http://127.0.0.1:8000`
5. Open an **`XAUUSD` H1** chart and attach `DemoBridgeEA`:
   - `InpBackendBaseUrl`: `http://127.0.0.1:8000`
   - `InpBridgeToken`: exact value of `MT5_EA_BRIDGE_TOKEN` from `.env`
   - `InpSymbol`: your demo broker's gold symbol (e.g. `XAUUSD`)
   - `InpTF`: `PERIOD_H1`
6. Check the MT5 **Experts** tab to confirm closed UTC candles are uploading to `/api/mt5-ea/candles` and pending demo commands are polled safely.

## 4. Running the PostgreSQL Test Suite

Create the isolated test database once, then run `pytest` inside Docker (Python 3.12):

```powershell
docker compose exec -T postgres psql -U trader -d postgres -c "CREATE DATABASE trading_bot_test;"
docker compose run --rm --no-deps -e TEST_DATABASE_URL="postgresql+psycopg://trader:change_me_local_only@postgres:5432/trading_bot_test" backend pytest -v
```

Verify Alembic migrations (upgrade & downgrade roundtrip):

```powershell
docker compose exec -T backend alembic downgrade base
docker compose exec -T backend alembic upgrade head
```

## 5. Honest Performance & Risk Disclaimer

- Algorithmic trading models trained on short historical windows frequently **underperform Buy-and-Hold** after trading fees, spread, slippage, and perpetual funding rates.
- This platform logs and displays **raw out-of-sample metrics** against Buy-and-Hold and Simple Moving Average baselines without cherry-picking. If a candidate model loses money or fails to beat the active champion on unseen data, promotion is rejected automatically.
- Use the **Kill Switch** button in the dashboard (or `POST /api/bots/{symbol}/{market_type}/kill-switch`) to immediately halt trading, and the **Rollback** button to atomically revert to any prior retired model version.
