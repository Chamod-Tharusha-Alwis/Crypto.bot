# AegisQuant / TradePilot — Production Gap List & 6-Phase Plan (Binance DEMO ONLY)

Generated strictly from auditing the current codebase (`6b39cbd`) and current Binance USD-M Futures Demo documentation (`demo-fapi.binance.com` + `wss://demo-fstream.binance.com`).

---

## Verified Gap List (Code Audit Findings)

### Phase 1 — Order Sync (Urgent: `1000CHEEMSUSDT` `db_only` Bug)
1. **No Binance Futures User Data Stream:** Zero WebSocket listener for `wss://demo-fstream.binance.com/ws/<listenKey>` (`POST /fapi/v1/listenKey`, `PUT /fapi/v1/listenKey` keepalive every 30m) handling `ALGO_UPDATE`, `ORDER_TRADE_UPDATE`, `ACCOUNT_UPDATE`, and `listenKeyExpired`.
2. **Reconciliation only runs once on startup, never every 1 minute or on reconnect:** `reconcile_positions_after_restart()` in `backend/app/runtime/reconciler.py` only runs in `main.py` lifespan. The 1-minute watchdog (`sl_watchdog.py`) only iterates `pos_map` (live exchange positions) and ignores `db_open_map` symbols that closed on the exchange — leaving TP/SL-closed trades like `1000CHEEMSUSDT` stuck as `status="open"` (`db_only`) forever.
3. **Partial fills not synced:** Neither `reconciler.py` nor `sl_watchdog.py` updates `trade.qty` when a partial fill reduces an open position, nor resizes/syncs leftover SL/TP orders.
4. **Algo SL/TP orders not reliably cancelled on close:** `_cancel_symbol_open_orders_safe()` in `backend/app/api/live_market.py` and `BinanceDemoExecutor.close_position_market()` only call `cancel_all_orders` / `fetch_open_orders`, missing Binance Futures Algo Service conditional orders (`fapiPrivateDeleteAlgoOrder` / `fapiPrivateDeleteAlgoOpenOrders` / `fapiPrivateGetOpenAlgoOrders`).
5. **Manual Close marks DB closed even when Binance API fails (`live_market.py:1735-1770`):** `close_open_demo_position()` catches exchange exceptions and falls through to `if not used_exchange:` — marking the trade `closed` in PostgreSQL while the live position remains open on Binance Demo! Also cancels SL/TP *before* submitting the reduce-only close order instead of *after* confirming the close filled.
6. **`demo-fstream.binance.com` missing from `ALLOWED_BINANCE_DEMO_HOSTS`** in `backend/app/safety.py` (needed to strictly lock User Data Stream WS URLs to demo-only).

### Phase 2 — Accounting & Restart Diagnostics
7. **Downtime-reconciled trades have NULL exit price & PnL (`reconciler.py:328-335`):** Marks `reason="reconciled_closed_during_downtime"` without fetching actual fill price, realized PnL, commission, and funding from Binance Demo `/fapi/v1/userTrades` and `/fapi/v1/income`.
8. **Unknown values coerced to `$0.00` instead of `"pending"`:** `reports.py`, `live_market.py`, and `HistoryPage.tsx` do `float(t.pnl or 0.0)` and `fmtUsd(0)` when `exit_price is None` or `pnl is None` (`accounting_status="pending"` does not exist yet).
9. **Income reconciliation tolerance too loose & unalerted (`live_market.py:394`):** Currently uses `$0.50` tolerance (`abs(pnl_diff) <= 0.50`) instead of **`$0.05`**, is not run periodically, and does not dispatch an alert or flag System Health on mismatch `> $0.05`.
10. **No restart / crash diagnostics:** `main.py` does not record boot events (`boot_id`, previous clean shutdown flag vs unexpected crash/OOM, container uptime, memory headroom) in PostgreSQL, making it hard to distinguish clean redeploys from OOM-killer (`exit 137`) or healthcheck restarts.

### Phase 3 — Safety
11. **Exchange TP failure silently ignored (`binance_demo.py:559-569`):** `execute()` swallows exceptions on `TAKE_PROFIT_MARKET` (`except Exception: pass`), and `sl_watchdog.py` only verifies SL — missing TP enforcement (restore missing TP once, or fail-close if either SL or TP cannot be enforced on exchange).
12. **No hard Max Drawdown lock in `RiskEngine` (`backend/app/risk/engine.py`):** Daily loss limit (3%), per-trade risk (1%), max open trades, and kill switch exist, but a persistent peak-to-trough Max Drawdown cap (e.g., 10% hard ceiling triggering the kill switch + alert) is not enforced on entry.

### Phase 4 — Security
13. **Existing controls strong; verify & audit:** Argon2id, 2FA TOTP, login rate limits, Caddy HTTPS + HSTS + CSP, Fernet encrypted per-user keys, withdrawal-key rejection, `npm audit = 0` already pass. Verify `demo-fstream.binance.com` demo lock, re-audit dependencies (`pip-audit` + `npm audit`), ensure no secrets leak in new WS/sync logs.

### Phase 5 — Operations
14. **Missing alerts & health checks for sync failure and PnL mismatch:** `preflight.py` checks #1–13 do not yet include Order Sync / User Data Stream health or Accounting/PnL Reconciliation (`<= $0.05`), and scheduler does not run periodic PnL reconciliation with `pnl_mismatch` alerting.
15. **Startup & shutdown lifecycle visibility:** Record clean shutdown in `lifespan` `finally:` so unexpected crashes/OOM restarts are detected immediately on next boot and logged + alerted.

### Phase 6 — UI & Strategy Reporting
16. **Accounting `"pending"` display & per-strategy Net PnL breakdown:** `HistoryPage.tsx` and `reports.py` need a per-strategy performance table (net PnL after fees & funding, win rate, PF, trade count per strategy) and `"Pending"` pill whenever `exit_price` or `pnl` is `null` (never `$0.00`).
17. **Explicit `"UNPROVEN (EXPERIMENTAL)"` labeling:** Trades from `mtf_experimental_fallback` (or any unapproved rule fallback) must display a clear `UNPROVEN` badge across `LivePositionsTable.tsx` and `HistoryPage.tsx`.
18. **Stale-data & sync-status indicator in UI:** Surface order sync health and stale-data warnings cleanly across desktop (1440px) and mobile (390px).

---

## 6-Phase Execution Plan

- **Phase 1 — Order Sync (`demo_user_stream.py`, `reconciler.py`, `sl_watchdog.py`, `binance_demo.py`, `live_market.py`, `scheduler.py`, `main.py`, `safety.py`):**
  1. Add `demo-fstream.binance.com` to demo-only WS URL lock in `safety.py`.
  2. Build `BinanceDemoUserDataStream` (`backend/app/runtime/user_stream.py`): `POST /fapi/v1/listenKey`, `PUT` keepalive every 30m, auto-reconnect with bounded backoff, handles `ALGO_UPDATE`, `ORDER_TRADE_UPDATE`, `ACCOUNT_UPDATE`, and `listenKeyExpired`, triggering immediate DB sync + leftover Algo/standard SL/TP cancellation + full reconciliation on reconnect!
  3. Upgrade `reconciler.py` + 1-minute scheduler job (`order_sync_and_sl_watchdog_1m`) to reconcile BOTH directions (open DB vs flat exchange -> fetch real fill/income & close + cancel leftover Algo/standard orders; open exchange vs DB -> sync partial fills / leverage / SL+TP!).
  4. Fix `close_open_demo_position()` & `BinanceDemoExecutor.close_position_market()`: strictly `reduceOnly=True`, submit close BEFORE cancelling SL/TP, cancel BOTH standard & Algo orders AFTER confirmed close, and **NEVER mark DB closed if the exchange API fails** (raise clean error to caller instead!).
  5. Add full Phase 1 tests (TP hit via `ALGO_UPDATE` + `ORDER_TRADE_UPDATE` reproducing `1000CHEEMSUSDT`, SL hit, partial fill, leftover SL/TP cancellation, manual close API failure never closing DB, stream disconnect + reconnect reconcile, 1m reconciliation).

- **Phase 2 — Correct Accounting & Restart Diagnostics (Alembic `0016_accounting_and_boot_diag.py`, `accounting.py`, `reconciler.py`, `live_market.py`, `main.py`):**
  1. Back up PostgreSQL before migration! Add non-destructive migration `0016_accounting_and_boot_diag` adding `trades.tp_order_id`, `trades.accounting_status` (`pending` | `reconciled` | `estimated`), and `trades.realized_pnl_source` (preserving 100% of existing trade history!).
  2. Build `backend/app/runtime/accounting.py` (`backfill_closed_trade_accounting` + `backfill_all_pending_trades` + `check_income_reconciliation_with_alert`): queries Binance Demo `/fapi/v1/userTrades` and `/fapi/v1/income` (`REALIZED_PNL`, `COMMISSION`, `FUNDING_FEE`) to fill real exit price, fees, funding, and realized PnL for ALL closed/downtime-reconciled trades (`1000CHEEMSUSDT` etc.); leaves `exit_price=None, pnl=None, accounting_status="pending"` when exchange history is unavailable (NEVER faking `$0.00`!).
  3. Tighten income reconciliation tolerance to **`$0.05`** (`PNL_MISMATCH_TOLERANCE_USDT = 0.05`), run on 15m schedule + on demand (`POST /api/account/backfill-accounting`), alert `CRITICAL pnl_mismatch` whenever `|db_net - exchange_net| > $0.05`.
  4. Add startup/shutdown boot tracker (`SystemLog` + `RuntimeHeartbeat` `app_lifecycle`) detecting clean shutdown vs unexpected restart/OOM + logging memory/RSS headroom and scheduler slow-job diagnostics.

- **Phase 3 — Safety (`binance_demo.py`, `sl_watchdog.py`, `risk/engine.py`, `safety.py`):**
  1. Enforce BOTH exchange-side SL AND TP at entry (`BinanceDemoExecutor.execute()` fail-closes reduce-only if EITHER SL or TP cannot be placed!) AND in 1-minute watchdog (`verify_and_protect_open_positions()` restores missing SL or TP once, else fail-closes reduce-only + alerts!).
  2. Add hard peak-to-trough **Max Drawdown** lock (`MAX_DRAWDOWN_LIMIT_PCT = 0.10`, non-overridable ceiling in `RiskEngine.evaluate()` tripping persistent kill switch + `CRITICAL max_drawdown_limit` alert).
  3. Verify idempotent `client_order_id`, daily loss limit, max positions, kill switch with regression tests.

- **Phase 4 — Security Verification & Audit:**
  1. Verify `demo-fstream.binance.com` demo-only WS validation rejects mainnet `fstream.binance.com`.
  2. Re-run `pip-audit`, `npm audit --omit=dev`, secret-hygiene check, and Phase 4 security test suite.

- **Phase 5 — Operations:**
  1. Add preflight checks #14 (`order_sync_stream` — User Data Stream + 1m sync health) and #15 (`pnl_reconciliation` — `$0.05` DB vs Binance income check) in `preflight.py`.
  2. Wire alerts for `sync_failure`, `missing_sl_tp`, `pnl_mismatch`, `unexpected_restart`, and `bot_down`.
  3. Re-test fresh-DB PostgreSQL backup & restore (`0016_accounting_and_boot_diag`), verify CI workflow and `DEPLOY.md` rollback steps.

- **Phase 6 — UI & Strategy Reporting (`reports.py`, `HistoryPage.tsx`, `LivePositionsTable.tsx`, `OverviewPage.tsx`, `SystemHealthPage.tsx`):**
  1. Add `by_strategy` net PnL (after fees & funding, win rate, PF, count, `unproven` flag) in `reports.py` and render Strategy Breakdown table on `HistoryPage.tsx`.
  2. Render `"Pending"` pill whenever `accounting_status === "pending"` or `exit_price == null` / `pnl == null` (never `$0.00`).
  3. Display explicit **`UNPROVEN (EXPERIMENTAL)`** badge on fallback trades (`mtf_experimental_fallback`) across Overview, Trade, and History.
  4. Surface Order Sync & Stale-Data state cleanly in UI, verify `npm test` + `tsc --noEmit && vite build` + full PostgreSQL pytest suite.
