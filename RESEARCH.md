# AegisQuant 2-Year Strategy Research Report (`RESEARCH.md`)

- **Generated:** 2027-01-01 08:13 UTC
- **Verdict:** **NO STRATEGY PASSED**
- **Universe:** 5 liquid USDT-M perpetuals (`BTCUSDT, ETHUSDT, SOLUSDT, BNBUSDT, XRPUSDT`)
- **Timeframes tested:** `4h` and `1h`
- **History span:** ~790 days (>2 full years) of **real public Binance market data** (read-only public klines & funding, ZERO Binance Demo synthetic prices)
  - Walk-forward / discovery window (first 80%): `2024-11-02` → `2026-07-25` (15,120 1h bars / 3,780 4h bars per coin)
  - Purge gap: `48 bars` (1h) / `12 bars` (4h)
  - Locked final holdout (final 20%, untouched during screening): `2026-07-27` → `2027-01-01` (3,792 1h bars / 948 4h bars per coin)
- **Costs & risk rules (unchanged, never weakened):** `5 bps` taker fee/side (`10 bps` round-trip), `2 bps` spread, `3 bps` slippage/side, real historical 8h funding rates, `2x` isolated leverage, `1%` risk/trade, `3%` daily loss limit, strict bar `t+1` open execution (no look-ahead).
- **Multiple-testing correction:** `12` strategies × `2` timeframes × `5` coins = **`120` variants tried**. Deflated Sharpe penalty = `sqrt(2 * ln(120)) * 0.25 = 0.774` subtracted from raw Sharpe.
- **Unchanged approval gates:** Net OOS return `> 0%`, trades `>= 30` per coin (`>= 60` portfolio), Deflated Sharpe `> 0.30`, raw Sharpe `<= 4.0`, worst-coin max DD `<= 25%`, `>= 3/5` liquid coins profitable, THEN single-shot positive Locked Holdout + 14-day forward paper period.

## 1. Data Provenance

| Coin | 4h Bars | 1h Bars | Price Source | Funding Source |
|---|---:|---:|---|---|
| BTCUSDT | 4,740 | 18,960 | `fapi_public` | `real_binance_fapi (2371 8h prints)` |
| ETHUSDT | 4,740 | 18,960 | `fapi_public` | `real_binance_fapi (2371 8h prints)` |
| SOLUSDT | 4,740 | 18,960 | `fapi_public` | `real_binance_fapi (2371 8h prints)` |
| BNBUSDT | 4,740 | 18,960 | `fapi_public` | `real_binance_fapi (2371 8h prints)` |
| XRPUSDT | 4,740 | 18,960 | `fapi_public` | `real_binance_fapi (2371 8h prints)` |

## 2. Portfolio-Level Walk-Forward Screening (All 24 Strategy × Timeframe Combinations)

| Strategy | TF | Total Trades (5 coins) | Coins Profitable | Mean Net Return | Mean PF | Mean Raw Sharpe | Deflated Sharpe (N=120) | Worst Coin Max DD | WF Gate | Reject Reason(s) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|
| `funding_rate` | `1h` | 29 | 4/5 | +1.49% | 0.69 | 0.40 | -0.37 | 5.86% | **REJECT** | total portfolio trades 29 < 60; deflated Sharpe -0.37 <= 0.30 (raw 0.40, N=120) |
| `funding_rate` | `4h` | 25 | 4/5 | +0.53% | 0.69 | 0.30 | -0.48 | 4.02% | **REJECT** | total portfolio trades 25 < 60; deflated Sharpe -0.48 <= 0.30 (raw 0.30, N=120) |
| `ema_cross` | `4h` | 896 | 3/5 | +2.73% | 0.98 | 0.13 | -0.65 | 47.65% | **REJECT** | deflated Sharpe -0.65 <= 0.30 (raw 0.13, N=120); worst coin DD 47.65% > 25% |
| `ema_50_200_trend` | `4h` | 607 | 2/5 | -1.69% | 1.00 | 0.07 | -0.70 | 38.76% | **REJECT** | mean net return -1.69% <= 0; deflated Sharpe -0.70 <= 0.30 (raw 0.07, N=120); worst coin DD 38.76% > 25%; only 2/5 coins profitable |
| `volatility_breakout` | `4h` | 802 | 3/5 | +4.90% | 1.01 | 0.04 | -0.73 | 24.26% | **REJECT** | deflated Sharpe -0.73 <= 0.30 (raw 0.04, N=120) |
| `carry_trend_low_turnover` | `4h` | 774 | 1/5 | -5.52% | 0.95 | -0.07 | -0.84 | 55.25% | **REJECT** | mean net return -5.52% <= 0; deflated Sharpe -0.84 <= 0.30 (raw -0.07, N=120); worst coin DD 55.25% > 25%; only 1/5 coins profitable |
| `ema_50_200_trend` | `1h` | 1082 | 2/5 | -10.37% | 0.89 | -0.16 | -0.94 | 51.55% | **REJECT** | mean net return -10.37% <= 0; deflated Sharpe -0.94 <= 0.30 (raw -0.16, N=120); worst coin DD 51.55% > 25%; only 2/5 coins profitable |
| `donchian_55_20_turtle` | `4h` | 649 | 1/5 | -8.09% | 0.86 | -0.20 | -0.97 | 44.07% | **REJECT** | mean net return -8.09% <= 0; deflated Sharpe -0.97 <= 0.30 (raw -0.20, N=120); worst coin DD 44.07% > 25%; only 1/5 coins profitable |
| `momentum_72_240_filtered` | `4h` | 952 | 2/5 | -12.56% | 0.88 | -0.34 | -1.11 | 44.22% | **REJECT** | mean net return -12.56% <= 0; deflated Sharpe -1.11 <= 0.30 (raw -0.34, N=120); worst coin DD 44.22% > 25%; only 2/5 coins profitable |
| `donchian_55_20_turtle` | `1h` | 1471 | 1/5 | -10.60% | 0.89 | -0.36 | -1.14 | 55.02% | **REJECT** | mean net return -10.60% <= 0; deflated Sharpe -1.14 <= 0.30 (raw -0.36, N=120); worst coin DD 55.02% > 25%; only 1/5 coins profitable |
| `ema_cross` | `1h` | 2063 | 1/5 | -23.18% | 0.86 | -0.49 | -1.27 | 63.90% | **REJECT** | mean net return -23.18% <= 0; deflated Sharpe -1.27 <= 0.30 (raw -0.49, N=120); worst coin DD 63.90% > 25%; only 1/5 coins profitable |
| `carry_trend_low_turnover` | `1h` | 1501 | 1/5 | -24.50% | 0.83 | -0.53 | -1.31 | 60.48% | **REJECT** | mean net return -24.50% <= 0; deflated Sharpe -1.31 <= 0.30 (raw -0.53, N=120); worst coin DD 60.48% > 25%; only 1/5 coins profitable |
| `momentum` | `4h` | 2212 | 1/5 | -20.60% | 0.85 | -0.80 | -1.58 | 35.60% | **REJECT** | mean net return -20.60% <= 0; deflated Sharpe -1.58 <= 0.30 (raw -0.80, N=120); worst coin DD 35.60% > 25%; only 1/5 coins profitable |
| `donchian_breakout` | `4h` | 1292 | 1/5 | -13.07% | 0.82 | -0.91 | -1.68 | 31.34% | **REJECT** | mean net return -13.07% <= 0; deflated Sharpe -1.68 <= 0.30 (raw -0.91, N=120); worst coin DD 31.34% > 25%; only 1/5 coins profitable |
| `lgbm_model` | `4h` | 1333 | 0/5 | -20.88% | 0.78 | -1.24 | -2.01 | 38.55% | **REJECT** | mean net return -20.88% <= 0; deflated Sharpe -2.01 <= 0.30 (raw -1.24, N=120); worst coin DD 38.55% > 25%; only 0/5 coins profitable |
| `momentum_72_240_filtered` | `1h` | 2545 | 0/5 | -44.23% | 0.69 | -1.73 | -2.50 | 56.46% | **REJECT** | mean net return -44.23% <= 0; deflated Sharpe -2.50 <= 0.30 (raw -1.73, N=120); worst coin DD 56.46% > 25%; only 0/5 coins profitable |
| `rsi_mean_reversion` | `4h` | 1090 | 0/5 | -32.82% | 0.66 | -1.92 | -2.70 | 51.54% | **REJECT** | mean net return -32.82% <= 0; deflated Sharpe -2.70 <= 0.30 (raw -1.92, N=120); worst coin DD 51.54% > 25%; only 0/5 coins profitable |
| `volatility_breakout` | `1h` | 3116 | 0/5 | -42.72% | 0.66 | -2.40 | -3.17 | 53.33% | **REJECT** | mean net return -42.72% <= 0; deflated Sharpe -3.17 <= 0.30 (raw -2.40, N=120); worst coin DD 53.33% > 25%; only 0/5 coins profitable |
| `bollinger_reversion` | `4h` | 1673 | 0/5 | -41.53% | 0.61 | -2.58 | -3.36 | 54.65% | **REJECT** | mean net return -41.53% <= 0; deflated Sharpe -3.36 <= 0.30 (raw -2.58, N=120); worst coin DD 54.65% > 25%; only 0/5 coins profitable |
| `lgbm_model` | `1h` | 2140 | 0/5 | -29.17% | 0.63 | -2.68 | -3.46 | 46.19% | **REJECT** | mean net return -29.17% <= 0; deflated Sharpe -3.46 <= 0.30 (raw -2.68, N=120); worst coin DD 46.19% > 25%; only 0/5 coins profitable |
| `rsi_mean_reversion` | `1h` | 2922 | 0/5 | -46.75% | 0.63 | -3.03 | -3.80 | 64.90% | **REJECT** | mean net return -46.75% <= 0; deflated Sharpe -3.80 <= 0.30 (raw -3.03, N=120); worst coin DD 64.90% > 25%; only 0/5 coins profitable |
| `momentum` | `1h` | 5393 | 0/5 | -64.17% | 0.65 | -3.55 | -4.32 | 73.94% | **REJECT** | mean net return -64.17% <= 0; deflated Sharpe -4.32 <= 0.30 (raw -3.55, N=120); worst coin DD 73.94% > 25%; only 0/5 coins profitable |
| `donchian_breakout` | `1h` | 4969 | 0/5 | -57.77% | 0.59 | -4.06 | -4.83 | 67.67% | **REJECT** | mean net return -57.77% <= 0; deflated Sharpe -4.83 <= 0.30 (raw -4.06, N=120); worst coin DD 67.67% > 25%; only 0/5 coins profitable |
| `bollinger_reversion` | `1h` | 5399 | 0/5 | -69.91% | 0.56 | -5.09 | -5.87 | 79.09% | **REJECT** | mean net return -69.91% <= 0; deflated Sharpe -5.87 <= 0.30 (raw -5.09, N=120); worst coin DD 79.09% > 25%; only 0/5 coins profitable |

## 3. Locked Final Holdout Evaluation (Used AT MOST ONCE)

**No strategy passed walk-forward screening after realistic costs and multiple-testing correction (`N = 120` variants).**
Per strict scientific discipline, the locked final holdout was **NOT** mined or peeked to search for an alternative winner.

> **Plain conclusion:** **No strategy passed.** Do NOT lower approval gates. Live demo execution stays strictly in `signal_only` unless explicitly confirmed per-bot for experimental testing.

## 4. Low Trade-Count Audit (Insufficient Sample Size)

10 of 120 coin-timeframe runs produced fewer than `30` trades over the 20.8-month walk-forward window and **cannot be judged reliably without longer history or multi-coin pooling**:

| Strategy | Timeframe | Coins with <30 Trades | Trade Counts |
|---|---:|---:|---|
| `funding_rate` | `1h` | 5/5 | `[1, 1, 14, 8, 5]` |
| `funding_rate` | `4h` | 5/5 | `[1, 1, 13, 6, 4]` |

## 5. Full Per-Coin Variant Log (All 120 Variants Tried)

| Strategy | TF | Coin | Trades | Win Rate | Net Return | PF | Raw Sharpe | Deflated Sharpe | Max DD | Fees ($) | Funding ($) | WF Gate |
|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `bollinger_reversion` | `1h` | BNBUSDT | 1048 | 45.4% | -66.52% | 0.52 | -5.39 | -6.16 | 67.16% | $3331.05 | $-9.85 | REJECT |
| `bollinger_reversion` | `1h` | BTCUSDT | 1003 | 41.4% | -63.14% | 0.47 | -5.64 | -6.42 | 63.50% | $3195.75 | $1.36 | REJECT |
| `bollinger_reversion` | `1h` | ETHUSDT | 1113 | 45.9% | -78.80% | 0.51 | -6.10 | -6.88 | 79.09% | $2889.77 | $-19.69 | REJECT |
| `bollinger_reversion` | `1h` | SOLUSDT | 1099 | 48.9% | -68.37% | 0.64 | -4.17 | -4.95 | 68.64% | $3417.60 | $-29.94 | REJECT |
| `bollinger_reversion` | `1h` | XRPUSDT | 1136 | 48.4% | -72.72% | 0.64 | -4.16 | -4.93 | 72.98% | $3156.80 | $-13.27 | REJECT |
| `bollinger_reversion` | `4h` | BNBUSDT | 320 | 50.6% | -38.89% | 0.60 | -2.69 | -3.46 | 41.22% | $1257.70 | $-31.39 | REJECT |
| `bollinger_reversion` | `4h` | BTCUSDT | 305 | 50.2% | -33.95% | 0.58 | -2.64 | -3.42 | 35.24% | $1274.29 | $-17.46 | REJECT |
| `bollinger_reversion` | `4h` | ETHUSDT | 338 | 47.0% | -39.20% | 0.66 | -2.24 | -3.01 | 40.48% | $1295.52 | $-44.95 | REJECT |
| `bollinger_reversion` | `4h` | SOLUSDT | 350 | 48.9% | -41.36% | 0.65 | -2.34 | -3.11 | 42.32% | $1246.12 | $-61.17 | REJECT |
| `bollinger_reversion` | `4h` | XRPUSDT | 360 | 40.8% | -54.24% | 0.57 | -3.00 | -3.77 | 54.65% | $1157.11 | $-54.66 | REJECT |
| `carry_trend_low_turnover` | `1h` | BNBUSDT | 253 | 26.1% | -36.63% | 0.68 | -1.00 | -1.77 | 40.31% | $956.08 | $95.30 | REJECT |
| `carry_trend_low_turnover` | `1h` | BTCUSDT | 221 | 31.2% | -17.51% | 0.84 | -0.45 | -1.23 | 32.48% | $1020.40 | $67.04 | REJECT |
| `carry_trend_low_turnover` | `1h` | ETHUSDT | 328 | 22.6% | -37.59% | 0.78 | -0.76 | -1.53 | 50.78% | $1246.97 | $133.21 | REJECT |
| `carry_trend_low_turnover` | `1h` | SOLUSDT | 385 | 20.0% | -47.47% | 0.79 | -0.89 | -1.66 | 60.48% | $1550.80 | $181.17 | REJECT |
| `carry_trend_low_turnover` | `1h` | XRPUSDT | 314 | 21.3% | +16.71% | 1.06 | 0.43 | -0.35 | 46.13% | $2138.42 | $356.10 | REJECT |
| `carry_trend_low_turnover` | `4h` | BNBUSDT | 129 | 20.2% | -14.79% | 0.84 | -0.30 | -1.07 | 31.51% | $571.60 | $76.86 | REJECT |
| `carry_trend_low_turnover` | `4h` | BTCUSDT | 103 | 25.2% | -9.15% | 0.87 | -0.18 | -0.96 | 22.76% | $477.39 | $56.05 | REJECT |
| `carry_trend_low_turnover` | `4h` | ETHUSDT | 121 | 20.7% | +59.20% | 1.43 | 1.07 | 0.30 | 25.44% | $860.01 | $168.82 | REJECT |
| `carry_trend_low_turnover` | `4h` | SOLUSDT | 201 | 16.4% | -29.50% | 0.80 | -0.46 | -1.23 | 32.46% | $841.83 | $189.37 | REJECT |
| `carry_trend_low_turnover` | `4h` | XRPUSDT | 220 | 15.4% | -33.38% | 0.81 | -0.48 | -1.26 | 55.25% | $989.01 | $207.41 | REJECT |
| `donchian_55_20_turtle` | `1h` | BNBUSDT | 274 | 26.3% | -42.32% | 0.63 | -1.41 | -2.19 | 44.04% | $967.86 | $101.37 | REJECT |
| `donchian_55_20_turtle` | `1h` | BTCUSDT | 232 | 30.2% | -9.78% | 0.92 | -0.25 | -1.02 | 25.22% | $1089.63 | $36.19 | REJECT |
| `donchian_55_20_turtle` | `1h` | ETHUSDT | 301 | 24.9% | -15.41% | 0.92 | -0.24 | -1.02 | 37.68% | $1343.72 | $127.44 | REJECT |
| `donchian_55_20_turtle` | `1h` | SOLUSDT | 356 | 20.5% | -38.28% | 0.82 | -0.78 | -1.55 | 55.02% | $1469.54 | $209.92 | REJECT |
| `donchian_55_20_turtle` | `1h` | XRPUSDT | 308 | 25.3% | +52.79% | 1.14 | 0.87 | 0.09 | 37.71% | $2689.07 | $379.97 | REJECT |
| `donchian_55_20_turtle` | `4h` | BNBUSDT | 107 | 18.7% | -27.89% | 0.62 | -0.90 | -1.68 | 27.95% | $437.84 | $82.73 | REJECT |
| `donchian_55_20_turtle` | `4h` | BTCUSDT | 94 | 24.5% | -10.43% | 0.84 | -0.28 | -1.06 | 24.85% | $420.64 | $38.72 | REJECT |
| `donchian_55_20_turtle` | `4h` | ETHUSDT | 131 | 19.1% | -14.81% | 0.85 | -0.23 | -1.00 | 25.35% | $584.71 | $128.01 | REJECT |
| `donchian_55_20_turtle` | `4h` | SOLUSDT | 146 | 20.5% | -13.93% | 0.87 | -0.16 | -0.93 | 27.33% | $665.82 | $198.62 | REJECT |
| `donchian_55_20_turtle` | `4h` | XRPUSDT | 171 | 16.4% | +26.60% | 1.11 | 0.57 | -0.20 | 44.07% | $1439.06 | $347.26 | REJECT |
| `donchian_breakout` | `1h` | BNBUSDT | 1054 | 24.7% | -67.18% | 0.45 | -5.87 | -6.64 | 67.67% | $2955.74 | $10.54 | REJECT |
| `donchian_breakout` | `1h` | BTCUSDT | 980 | 25.7% | -56.25% | 0.50 | -5.27 | -6.05 | 56.25% | $3244.14 | $4.65 | REJECT |
| `donchian_breakout` | `1h` | ETHUSDT | 920 | 29.2% | -47.49% | 0.68 | -2.78 | -3.56 | 47.49% | $3252.94 | $16.42 | REJECT |
| `donchian_breakout` | `1h` | SOLUSDT | 1039 | 30.6% | -64.31% | 0.60 | -4.02 | -4.79 | 65.64% | $3028.87 | $14.93 | REJECT |
| `donchian_breakout` | `1h` | XRPUSDT | 976 | 30.5% | -53.64% | 0.70 | -2.36 | -3.13 | 58.27% | $3375.24 | $16.27 | REJECT |
| `donchian_breakout` | `4h` | BNBUSDT | 245 | 29.0% | -21.73% | 0.69 | -1.46 | -2.23 | 23.81% | $1128.64 | $27.74 | REJECT |
| `donchian_breakout` | `4h` | BTCUSDT | 265 | 30.2% | -28.61% | 0.56 | -2.38 | -3.15 | 31.34% | $1165.59 | $14.08 | REJECT |
| `donchian_breakout` | `4h` | ETHUSDT | 248 | 40.7% | -6.68% | 0.92 | -0.29 | -1.06 | 21.02% | $1316.10 | $40.83 | REJECT |
| `donchian_breakout` | `4h` | SOLUSDT | 277 | 30.7% | -19.54% | 0.82 | -0.87 | -1.64 | 26.34% | $1330.44 | $58.68 | REJECT |
| `donchian_breakout` | `4h` | XRPUSDT | 257 | 30.3% | +11.19% | 1.10 | 0.46 | -0.31 | 14.98% | $1467.83 | $54.93 | REJECT |
| `ema_50_200_trend` | `1h` | BNBUSDT | 190 | 19.5% | -33.04% | 0.66 | -0.87 | -1.64 | 33.46% | $732.11 | $100.56 | REJECT |
| `ema_50_200_trend` | `1h` | BTCUSDT | 151 | 25.8% | -13.18% | 0.83 | -0.31 | -1.09 | 29.69% | $672.80 | $74.71 | REJECT |
| `ema_50_200_trend` | `1h` | ETHUSDT | 211 | 24.2% | +11.55% | 1.08 | 0.36 | -0.41 | 27.97% | $1079.94 | $155.78 | REJECT |
| `ema_50_200_trend` | `1h` | SOLUSDT | 251 | 22.7% | -23.14% | 0.87 | -0.28 | -1.05 | 41.10% | $1192.61 | $239.60 | REJECT |
| `ema_50_200_trend` | `1h` | XRPUSDT | 279 | 21.5% | +5.97% | 1.02 | 0.28 | -0.49 | 51.55% | $2024.91 | $344.30 | REJECT |
| `ema_50_200_trend` | `4h` | BNBUSDT | 80 | 22.5% | +12.80% | 1.19 | 0.42 | -0.35 | 18.48% | $422.29 | $17.31 | REJECT |
| `ema_50_200_trend` | `4h` | BTCUSDT | 80 | 23.8% | -2.05% | 0.96 | 0.03 | -0.74 | 17.21% | $378.31 | $53.21 | REJECT |
| `ema_50_200_trend` | `4h` | ETHUSDT | 116 | 12.1% | +22.60% | 1.19 | 0.55 | -0.22 | 27.89% | $666.01 | $100.06 | REJECT |
| `ema_50_200_trend` | `4h` | SOLUSDT | 175 | 14.3% | -37.30% | 0.69 | -0.72 | -1.50 | 38.76% | $662.52 | $153.75 | REJECT |
| `ema_50_200_trend` | `4h` | XRPUSDT | 156 | 23.7% | -4.50% | 0.96 | 0.07 | -0.70 | 28.95% | $749.25 | $179.83 | REJECT |
| `ema_cross` | `1h` | BNBUSDT | 337 | 29.7% | -16.58% | 0.88 | -0.31 | -1.09 | 32.32% | $1394.73 | $127.84 | REJECT |
| `ema_cross` | `1h` | BTCUSDT | 340 | 27.1% | -26.75% | 0.81 | -0.78 | -1.56 | 38.87% | $1457.17 | $56.95 | REJECT |
| `ema_cross` | `1h` | ETHUSDT | 443 | 23.5% | -43.62% | 0.78 | -0.94 | -1.71 | 53.29% | $1566.74 | $122.34 | REJECT |
| `ema_cross` | `1h` | SOLUSDT | 498 | 23.1% | -48.69% | 0.80 | -0.89 | -1.67 | 63.90% | $1808.69 | $230.75 | REJECT |
| `ema_cross` | `1h` | XRPUSDT | 445 | 23.6% | +19.75% | 1.04 | 0.46 | -0.31 | 45.48% | $3553.73 | $435.16 | REJECT |
| `ema_cross` | `4h` | BNBUSDT | 153 | 24.2% | -24.14% | 0.75 | -0.50 | -1.28 | 31.48% | $681.63 | $139.92 | REJECT |
| `ema_cross` | `4h` | BTCUSDT | 122 | 29.5% | -2.77% | 0.96 | 0.03 | -0.75 | 23.88% | $579.10 | $108.07 | REJECT |
| `ema_cross` | `4h` | ETHUSDT | 197 | 22.3% | +10.85% | 1.06 | 0.35 | -0.43 | 32.52% | $1117.25 | $199.43 | REJECT |
| `ema_cross` | `4h` | SOLUSDT | 199 | 23.6% | +2.84% | 1.02 | 0.22 | -0.56 | 27.53% | $1081.48 | $273.45 | REJECT |
| `ema_cross` | `4h` | XRPUSDT | 225 | 20.9% | +26.84% | 1.09 | 0.55 | -0.23 | 47.65% | $1808.88 | $375.42 | REJECT |
| `funding_rate` | `1h` | BNBUSDT | 8 | 50.0% | +0.20% | 1.07 | 0.08 | -0.69 | 1.44% | $40.19 | $-4.24 | REJECT |
| `funding_rate` | `1h` | BTCUSDT | 1 | 100.0% | +0.78% | 0.00 | 0.50 | -0.28 | 0.59% | $4.96 | $-2.31 | REJECT |
| `funding_rate` | `1h` | ETHUSDT | 1 | 100.0% | +2.42% | 0.00 | 1.17 | 0.39 | 0.48% | $4.88 | $-2.19 | REJECT |
| `funding_rate` | `1h` | SOLUSDT | 14 | 35.7% | +5.44% | 1.71 | 0.56 | -0.22 | 5.86% | $71.99 | $-49.73 | REJECT |
| `funding_rate` | `1h` | XRPUSDT | 5 | 20.0% | -1.39% | 0.67 | -0.30 | -1.07 | 4.20% | $24.54 | $-9.07 | REJECT |
| `funding_rate` | `4h` | BNBUSDT | 6 | 50.0% | +1.12% | 1.69 | 0.42 | -0.35 | 1.62% | $30.51 | $-4.24 | REJECT |
| `funding_rate` | `4h` | BTCUSDT | 1 | 100.0% | +1.67% | 0.00 | 1.01 | 0.23 | 0.04% | $4.92 | $-2.27 | REJECT |
| `funding_rate` | `4h` | ETHUSDT | 1 | 100.0% | +0.09% | 0.00 | 0.20 | -0.58 | 0.20% | $4.99 | $-2.29 | REJECT |
| `funding_rate` | `4h` | SOLUSDT | 13 | 23.1% | +0.92% | 1.09 | 0.12 | -0.65 | 4.02% | $66.06 | $-48.91 | REJECT |
| `funding_rate` | `4h` | XRPUSDT | 4 | 25.0% | -1.14% | 0.64 | -0.26 | -1.04 | 3.14% | $19.74 | $-8.88 | REJECT |
| `lgbm_model` | `1h` | BNBUSDT | 522 | 37.2% | -43.26% | 0.46 | -4.01 | -4.79 | 43.37% | $1927.01 | $6.37 | REJECT |
| `lgbm_model` | `1h` | BTCUSDT | 623 | 41.4% | -46.18% | 0.41 | -5.08 | -5.85 | 46.19% | $2264.03 | $1.98 | REJECT |
| `lgbm_model` | `1h` | ETHUSDT | 654 | 43.6% | -40.87% | 0.62 | -3.07 | -3.84 | 44.15% | $2575.78 | $-3.70 | REJECT |
| `lgbm_model` | `1h` | SOLUSDT | 174 | 40.8% | -13.31% | 0.72 | -1.10 | -1.87 | 15.15% | $823.11 | $-10.55 | REJECT |
| `lgbm_model` | `1h` | XRPUSDT | 167 | 46.1% | -2.22% | 0.95 | -0.15 | -0.92 | 10.92% | $798.15 | $-7.71 | REJECT |
| `lgbm_model` | `4h` | BNBUSDT | 241 | 44.0% | -31.53% | 0.62 | -2.23 | -3.00 | 34.28% | $1020.38 | $14.01 | REJECT |
| `lgbm_model` | `4h` | BTCUSDT | 297 | 46.5% | -20.09% | 0.74 | -1.45 | -2.22 | 24.44% | $1306.84 | $4.79 | REJECT |
| `lgbm_model` | `4h` | ETHUSDT | 304 | 45.1% | -16.71% | 0.85 | -0.75 | -1.53 | 25.56% | $1334.08 | $8.92 | REJECT |
| `lgbm_model` | `4h` | SOLUSDT | 250 | 32.8% | -33.75% | 0.69 | -1.72 | -2.49 | 38.55% | $1089.62 | $4.48 | REJECT |
| `lgbm_model` | `4h` | XRPUSDT | 241 | 44.0% | -2.34% | 0.98 | -0.06 | -0.83 | 13.84% | $1249.35 | $2.01 | REJECT |
| `momentum` | `1h` | BNBUSDT | 908 | 26.1% | -65.16% | 0.54 | -4.21 | -4.99 | 65.29% | $2662.33 | $20.21 | REJECT |
| `momentum` | `1h` | BTCUSDT | 808 | 27.4% | -61.79% | 0.51 | -5.07 | -5.85 | 63.46% | $2586.05 | $0.69 | REJECT |
| `momentum` | `1h` | ETHUSDT | 1122 | 33.8% | -59.25% | 0.71 | -2.89 | -3.67 | 60.39% | $3817.90 | $29.76 | REJECT |
| `momentum` | `1h` | SOLUSDT | 1325 | 33.7% | -72.81% | 0.69 | -3.47 | -4.24 | 73.94% | $3715.72 | $45.59 | REJECT |
| `momentum` | `1h` | XRPUSDT | 1230 | 33.1% | -61.85% | 0.79 | -2.08 | -2.85 | 71.97% | $4522.04 | $55.06 | REJECT |
| `momentum` | `4h` | BNBUSDT | 383 | 35.0% | -29.33% | 0.75 | -1.23 | -2.00 | 30.87% | $1575.22 | $60.65 | REJECT |
| `momentum` | `4h` | BTCUSDT | 379 | 38.3% | -31.39% | 0.70 | -1.73 | -2.50 | 35.60% | $1587.05 | $15.80 | REJECT |
| `momentum` | `4h` | ETHUSDT | 478 | 36.0% | -26.50% | 0.85 | -0.82 | -1.59 | 30.34% | $2139.00 | $72.80 | REJECT |
| `momentum` | `4h` | SOLUSDT | 503 | 36.0% | -16.23% | 0.93 | -0.37 | -1.15 | 30.39% | $2587.66 | $139.78 | REJECT |
| `momentum` | `4h` | XRPUSDT | 469 | 36.0% | +0.44% | 1.00 | 0.14 | -0.64 | 33.48% | $2901.25 | $163.23 | REJECT |
| `momentum_72_240_filtered` | `1h` | BNBUSDT | 444 | 22.3% | -44.58% | 0.59 | -2.07 | -2.85 | 50.15% | $1649.31 | $61.01 | REJECT |
| `momentum_72_240_filtered` | `1h` | BTCUSDT | 441 | 22.4% | -47.04% | 0.52 | -2.79 | -3.56 | 47.61% | $1604.66 | $27.01 | REJECT |
| `momentum_72_240_filtered` | `1h` | ETHUSDT | 553 | 22.4% | -47.18% | 0.75 | -1.57 | -2.35 | 47.98% | $2246.58 | $95.95 | REJECT |
| `momentum_72_240_filtered` | `1h` | SOLUSDT | 580 | 24.7% | -53.79% | 0.72 | -1.62 | -2.39 | 56.46% | $2055.97 | $136.15 | REJECT |
| `momentum_72_240_filtered` | `1h` | XRPUSDT | 527 | 26.2% | -28.57% | 0.88 | -0.59 | -1.36 | 55.01% | $2702.75 | $160.06 | REJECT |
| `momentum_72_240_filtered` | `4h` | BNBUSDT | 144 | 31.9% | +8.12% | 1.12 | 0.36 | -0.41 | 9.73% | $765.63 | $58.71 | REJECT |
| `momentum_72_240_filtered` | `4h` | BTCUSDT | 157 | 24.8% | -18.14% | 0.72 | -0.75 | -1.52 | 22.80% | $689.81 | $5.74 | REJECT |
| `momentum_72_240_filtered` | `4h` | ETHUSDT | 179 | 29.0% | +21.45% | 1.18 | 0.59 | -0.19 | 19.27% | $1027.61 | $72.60 | REJECT |
| `momentum_72_240_filtered` | `4h` | SOLUSDT | 237 | 24.5% | -36.15% | 0.70 | -0.86 | -1.63 | 40.79% | $904.46 | $128.24 | REJECT |
| `momentum_72_240_filtered` | `4h` | XRPUSDT | 235 | 21.7% | -38.10% | 0.68 | -1.03 | -1.80 | 44.22% | $906.82 | $119.26 | REJECT |
| `rsi_mean_reversion` | `1h` | BNBUSDT | 519 | 51.4% | -49.82% | 0.54 | -3.73 | -4.50 | 51.29% | $1837.39 | $-23.14 | REJECT |
| `rsi_mean_reversion` | `1h` | BTCUSDT | 545 | 52.7% | -42.37% | 0.53 | -3.42 | -4.20 | 44.11% | $2038.60 | $-8.07 | REJECT |
| `rsi_mean_reversion` | `1h` | ETHUSDT | 648 | 54.3% | -63.18% | 0.55 | -4.21 | -4.99 | 64.90% | $1936.41 | $-31.47 | REJECT |
| `rsi_mean_reversion` | `1h` | SOLUSDT | 595 | 59.2% | -36.23% | 0.77 | -1.82 | -2.59 | 39.57% | $2442.28 | $-61.52 | REJECT |
| `rsi_mean_reversion` | `1h` | XRPUSDT | 615 | 55.8% | -42.17% | 0.74 | -1.95 | -2.72 | 46.37% | $2237.08 | $-32.88 | REJECT |
| `rsi_mean_reversion` | `4h` | BNBUSDT | 175 | 46.9% | -27.26% | 0.66 | -1.78 | -2.56 | 33.58% | $801.01 | $-29.57 | REJECT |
| `rsi_mean_reversion` | `4h` | BTCUSDT | 187 | 55.6% | -24.98% | 0.64 | -1.86 | -2.63 | 25.87% | $839.06 | $-21.61 | REJECT |
| `rsi_mean_reversion` | `4h` | ETHUSDT | 253 | 40.7% | -50.47% | 0.53 | -3.16 | -3.93 | 51.54% | $877.99 | $-44.25 | REJECT |
| `rsi_mean_reversion` | `4h` | SOLUSDT | 240 | 45.0% | -33.62% | 0.71 | -1.69 | -2.47 | 39.29% | $1013.00 | $-76.96 | REJECT |
| `rsi_mean_reversion` | `4h` | XRPUSDT | 235 | 40.8% | -27.75% | 0.76 | -1.12 | -1.90 | 30.56% | $931.00 | $-50.90 | REJECT |
| `volatility_breakout` | `1h` | BNBUSDT | 613 | 23.0% | -41.28% | 0.64 | -2.45 | -3.22 | 41.28% | $2320.31 | $19.45 | REJECT |
| `volatility_breakout` | `1h` | BTCUSDT | 642 | 23.8% | -52.62% | 0.46 | -4.38 | -5.15 | 52.62% | $2183.54 | $9.06 | REJECT |
| `volatility_breakout` | `1h` | ETHUSDT | 577 | 26.0% | -22.69% | 0.84 | -0.95 | -1.72 | 27.70% | $2726.69 | $33.89 | REJECT |
| `volatility_breakout` | `1h` | SOLUSDT | 641 | 24.6% | -52.12% | 0.63 | -2.62 | -3.40 | 53.33% | $2111.01 | $39.26 | REJECT |
| `volatility_breakout` | `1h` | XRPUSDT | 643 | 23.2% | -44.88% | 0.74 | -1.61 | -2.38 | 51.14% | $2441.56 | $37.67 | REJECT |
| `volatility_breakout` | `4h` | BNBUSDT | 149 | 27.5% | -10.09% | 0.82 | -0.47 | -1.25 | 14.20% | $698.37 | $35.79 | REJECT |
| `volatility_breakout` | `4h` | BTCUSDT | 164 | 28.7% | -17.08% | 0.69 | -1.10 | -1.88 | 24.26% | $730.62 | $23.41 | REJECT |
| `volatility_breakout` | `4h` | ETHUSDT | 158 | 30.4% | +22.59% | 1.26 | 0.86 | 0.09 | 17.12% | $971.98 | $87.44 | REJECT |
| `volatility_breakout` | `4h` | SOLUSDT | 177 | 33.9% | +4.39% | 1.05 | 0.23 | -0.54 | 15.68% | $963.59 | $126.33 | REJECT |
| `volatility_breakout` | `4h` | XRPUSDT | 154 | 28.6% | +24.68% | 1.23 | 0.70 | -0.07 | 17.72% | $1020.76 | $90.25 | REJECT |

## 6. Reproducibility

Run inside the backend Docker container (read-only public data, no keys required):
```bash
docker compose run --rm -v "$(pwd):/workspace" backend python /workspace/backend/scripts/run_2y_strategy_research.py /workspace/RESEARCH.md
```
