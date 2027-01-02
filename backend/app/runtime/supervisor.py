"""24/7 crash-resilient DemoTradingSupervisor with startup reconciliation, hourly closed-candle
collection, Market Safety Filter enforcement, signal_only / auto_demo bot execution, and heartbeats."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import httpx
import lightgbm as lgb
import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.analysis.mtf import compute_mtf_analysis
from app.analysis.news import NewsFeedSnapshot, fetch_untrusted_news_snapshot
from app.analysis.safety_filter import (
    DECISION_PAUSE,
    DECISION_REDUCE,
    SafetyFilterDecision,
    evaluate_market_safety,
    load_incident_first_seen_from_db,
    persist_and_notify_safety_decision,
)
from app.collector.binance_public import fetch_binance_funding_rates, fetch_binance_klines
from app.collector.service import ingest_candles, ingest_funding_rates, load_candles_df, load_funding_rates_df
from app.config import get_settings
from app.db.models import BotState, Candle, ModelVersion, RuntimeHeartbeat, ScannerSignal, Trade
from app.execution.binance_demo import (
    BinanceDemoExecutor,
    build_binance_demo_client,
    make_deterministic_client_order_id,
)
from app.execution.mt5_ea_executor import enqueue_mt5_demo_order
from app.ml.walk_forward import load_model_and_predict_latest
from app.observability.alerts import dispatch_alert
from app.observability.logging import record_system_log, redact_text
from app.risk.dynamic_leverage import get_leverage_bracket_cache, select_dynamic_leverage
from app.risk.engine import AccountState, MarketSnapshot, OrderIntent, RiskEngine, get_or_create_bot_state
from app.risk.trading_settings import (
    check_symbol_and_direction_allowed,
    get_or_create_trading_settings,
    serialize_trading_settings,
)
from app.runtime.reconciler import (
    ExchangePositionSnapshot,
    ExchangeStopOrderSnapshot,
    ReconciliationReport,
    normalize_exchange_symbol,
    reconcile_positions_after_restart,
)
from app.safety import (
    EXECUTION_MODE_AUTO_DEMO,
    EXECUTION_MODE_SIGNAL_ONLY,
    MARKET_TYPE_FUTURES,
    MARKET_TYPE_MT5_DEMO,
    MARKET_TYPE_SPOT,
    SafetyViolationError,
    assert_execution_mode_allowed,
    assert_paper_demo_mode,
)
from app.scanner.service import SCANNER_BOT_SYMBOL
from app.scanner.universe import fetch_top_usdtm_perpetuals

HOURLY_WORKER_NAME = "hourly_demo_trading_supervisor"
AUTO_30M_WORKER_NAME = "auto_run_30m_cycle"
DAILY_RETRAIN_WORKER_NAME = "daily_model_retraining"


def update_heartbeat(
    session: Session,
    worker_name: str,
    status: str = "running",
    last_decision: str | None = None,
    reconciled: bool = False,
    last_error: str | None = None,
) -> RuntimeHeartbeat:
    now = datetime.now(timezone.utc)
    hb = session.get(RuntimeHeartbeat, worker_name)
    if hb is None:
        hb = RuntimeHeartbeat(
            worker_name=worker_name,
            status=status,
            last_heartbeat_at=now,
            last_reconciled_at=now if reconciled else None,
            last_decision=last_decision,
            cycle_count=1,
            last_error=redact_text(last_error) if last_error else None,
        )
        session.add(hb)
    else:
        hb.status = status
        hb.last_heartbeat_at = now
        if reconciled:
            hb.last_reconciled_at = now
        if last_decision is not None:
            hb.last_decision = last_decision
        hb.cycle_count += 1
        hb.last_error = redact_text(last_error) if last_error else None
    session.commit()
    session.refresh(hb)
    return hb


def collect_latest_demo_market_data(
    session: Session,
    candle_limit: int = 50,
    funding_limit: int = 30,
    include_top30: bool = True,
    top_n: int = 40,
    timeframe: str = "1h",
    http_client: httpx.Client | None = None,
) -> dict[str, object]:
    """Collect closed UTC 1h candles for BTCUSDT (futures + spot), funding rates, and top-N futures."""
    assert_paper_demo_mode(get_settings().trading_mode)
    now = datetime.now(timezone.utc)
    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=15.0)

    summary: dict[str, Any] = {
        "timeframe": timeframe,
        "collected_at_utc": now.isoformat(),
        "btcusdt_futures_inserted": 0,
        "btcusdt_spot_inserted": 0,
        "funding_inserted": 0,
        "top30_symbols_collected": 0,
        "top30_candles_inserted": 0,
        "errors": [],
    }

    try:
        # 1. BTCUSDT USDT-M Futures closed 1h candles
        fut_raw = fetch_binance_klines(
            "BTCUSDT", MARKET_TYPE_FUTURES, timeframe, limit=candle_limit, client=client
        )
        rep_fut = ingest_candles(
            session, fut_raw, "BTCUSDT", MARKET_TYPE_FUTURES, timeframe, "binance_demo_futures", now_utc=now
        )
        summary["btcusdt_futures_inserted"] = rep_fut.rows_inserted

        # 2. BTCUSDT Spot closed 1h candles (strictly separated market_type="spot")
        spot_raw = fetch_binance_klines(
            "BTCUSDT", MARKET_TYPE_SPOT, timeframe, limit=candle_limit, client=client
        )
        rep_spot = ingest_candles(
            session, spot_raw, "BTCUSDT", MARKET_TYPE_SPOT, timeframe, "binance_demo_spot", now_utc=now
        )
        summary["btcusdt_spot_inserted"] = rep_spot.rows_inserted

        # 3. BTCUSDT Perpetual 8h funding rates
        fr_raw = fetch_binance_funding_rates("BTCUSDT", limit=funding_limit, client=client)
        rep_fr = ingest_funding_rates(session, fr_raw, "BTCUSDT", now_utc=now)
        summary["funding_inserted"] = rep_fr["rows_inserted"]

        # 4. Top-N screened USDT-M perpetual universe + any coins with currently open positions
        if include_top30 and top_n > 0:
            try:
                from app.scanner.all_coin import fetch_and_screen_all_usdtm_perpetuals

                _, shortlist = fetch_and_screen_all_usdtm_perpetuals(
                    shortlist_n=top_n, now_utc=now, client=client
                )
                open_fut_syms = list(
                    session.scalars(
                        select(Trade.symbol).where(
                            Trade.market_type == MARKET_TYPE_FUTURES,
                            Trade.status == "open",
                        )
                    ).all()
                )
                sync_symbols = list(
                    dict.fromkeys([c.symbol for c in shortlist] + open_fut_syms)
                )
                collected_syms = 0
                inserted_total = 0
                for sym in sync_symbols:
                    if sym == "BTCUSDT":
                        collected_syms += 1
                        continue
                    try:
                        c_raw = fetch_binance_klines(
                            sym, MARKET_TYPE_FUTURES, timeframe, limit=candle_limit, client=client
                        )
                        c_rep = ingest_candles(
                            session,
                            c_raw,
                            sym,
                            MARKET_TYPE_FUTURES,
                            timeframe,
                            "binance_demo_futures",
                            now_utc=now,
                        )
                        collected_syms += 1
                        inserted_total += c_rep.rows_inserted
                    except Exception as exc:
                        summary["errors"].append(f"{sym}: {redact_text(str(exc))}")
                summary["top30_symbols_collected"] = collected_syms
                summary["top30_candles_inserted"] = inserted_total
            except Exception as exc:
                summary["errors"].append(f"universe: {redact_text(str(exc))}")
    finally:
        if owns_client:
            client.close()

    record_system_log(
        session,
        "INFO",
        "collector",
        (
            f"Collected closed {timeframe} data: BTCUSDT_fut=+{summary['btcusdt_futures_inserted']}, "
            f"BTCUSDT_spot=+{summary['btcusdt_spot_inserted']}, funding=+{summary['funding_inserted']}, "
            f"top30={summary['top30_symbols_collected']} symbols (+{summary['top30_candles_inserted']} bars)"
        ),
    )
    return summary


def fetch_demo_exchange_snapshots_safe(
    market_type: str = MARKET_TYPE_FUTURES,
) -> tuple[list[ExchangePositionSnapshot], list[ExchangeStopOrderSnapshot]]:
    """Fetch open demo positions (with true exchange leverage) & stop orders via CCXT enable_demo_trading(True)."""
    settings = get_settings()
    if not settings.binance_demo_api_key or not settings.binance_demo_api_secret:
        return [], []

    from app.api.live_market import _fetch_exchange_leverage_maps, extract_exchange_position_leverage

    exchange = build_binance_demo_client(market_type=market_type)
    positions: list[ExchangePositionSnapshot] = []
    stops: list[ExchangeStopOrderSnapshot] = []

    if market_type == MARKET_TYPE_FUTURES:
        exchange.options["warnOnFetchOpenOrdersWithoutSymbol"] = False
        fetch_oo_opts = exchange.options.get("fetchOpenOrders")
        if isinstance(fetch_oo_opts, dict):
            fetch_oo_opts["warnWithoutSymbol"] = False
        else:
            exchange.options["fetchOpenOrders"] = {"warnWithoutSymbol": False}

        raw_pos = exchange.fetch_positions()
        v2_lev_map, bal_lev_map = _fetch_exchange_leverage_maps(exchange)
        for p in raw_pos:
            info = p.get("info") if isinstance(p.get("info"), dict) else {}
            raw_amt = info.get("positionAmt")
            pos_amt = float(raw_amt) if raw_amt not in (None, "") else 0.0
            contracts = abs(float(p.get("contracts") or 0.0)) or abs(pos_amt)
            if contracts <= 0:
                continue
            sym = normalize_exchange_symbol(p.get("symbol") or info.get("symbol"))
            if not sym:
                continue
            raw_side = str(p.get("side") or "").lower()
            if raw_side in ("long", "short"):
                side = raw_side
            else:
                side = "long" if pos_amt >= 0 else "short"
            entry_px = float(p.get("entryPrice") or info.get("entryPrice") or 0.0)
            notional = abs(float(p.get("notional") or info.get("notional") or (entry_px * contracts)))
            raw_margin = float(
                p.get("initialMargin")
                or info.get("positionInitialMargin")
                or info.get("isolatedWallet")
                or 0.0
            )
            lev_val, _ = extract_exchange_position_leverage(
                p,
                info,
                v2_lev_map=v2_lev_map,
                bal_lev_map=bal_lev_map,
                notional=notional,
                margin_used=raw_margin,
                symbol=sym,
            )
            mm = str(p.get("marginMode") or info.get("marginType") or "isolated").lower()
            positions.append(
                ExchangePositionSnapshot(
                    symbol=sym,
                    side=side,
                    qty=contracts,
                    entry_price=entry_px,
                    leverage=max(1, int(lev_val or 2)),
                    margin_mode=mm,
                )
            )
        # Fetch BOTH standard open orders AND Binance Algo/Conditional open orders (fixes BANANAUSDT false alarm!)
        from app.api.live_market import _fetch_all_demo_open_order_snapshots

        all_open_snaps, _ = _fetch_all_demo_open_order_snapshots(exchange)
        for o in all_open_snaps:
            otype = o.order_type.upper()
            stop_px = o.stop_price if o.stop_price > 0 else o.price
            if "STOP" in otype and "TAKE_PROFIT" not in otype and stop_px > 0 and o.symbol:
                stops.append(
                    ExchangeStopOrderSnapshot(
                        order_id=o.order_id,
                        symbol=o.symbol,
                        stop_price=stop_px,
                        qty=o.qty,
                    )
                )
    return positions, stops


class RuntimeSupervisor:
    """Manages startup reconciliation, 24/7 guarded safety-filter scans, bot execution, and heartbeats."""

    def __init__(self, worker_name: str = HOURLY_WORKER_NAME) -> None:
        self.worker_name = worker_name

    def startup_reconcile(
        self,
        session: Session,
        market_type: str = MARKET_TYPE_FUTURES,
        exchange_positions: list[ExchangePositionSnapshot] | None = None,
        exchange_stop_orders: list[ExchangeStopOrderSnapshot] | None = None,
        place_stop_fn=None,
        close_position_fn=None,
    ) -> ReconciliationReport:
        assert_paper_demo_mode(get_settings().trading_mode)
        try:
            cancel_sym_fn = None
            backfill_fn = None
            if exchange_positions is None or exchange_stop_orders is None:
                ex_pos, ex_stops = fetch_demo_exchange_snapshots_safe(market_type=market_type)
                if market_type == MARKET_TYPE_FUTURES:
                    settings = get_settings()
                    if settings.binance_demo_api_key and settings.binance_demo_api_secret:
                        try:
                            from app.execution.binance_demo import (
                                _ccxt_symbol,
                                cancel_all_symbol_exit_orders,
                            )
                            from app.runtime.accounting import backfill_closed_trade_from_binance

                            _ex_for_cancel = build_binance_demo_client(MARKET_TYPE_FUTURES)
                            cancel_sym_fn = lambda s: cancel_all_symbol_exit_orders(
                                _ex_for_cancel, _ccxt_symbol(s, MARKET_TYPE_FUTURES), s
                            )
                            backfill_fn = lambda sess, tr: backfill_closed_trade_from_binance(
                                sess, tr, futures_exchange=_ex_for_cancel
                            )
                        except Exception:
                            cancel_sym_fn = None
                            backfill_fn = None
            else:
                ex_pos, ex_stops = exchange_positions, exchange_stop_orders

            report = reconcile_positions_after_restart(
                session=session,
                market_type=market_type,
                exchange_positions=ex_pos,
                exchange_stop_orders=ex_stops,
                place_stop_fn=place_stop_fn,
                close_position_fn=close_position_fn,
                cancel_symbol_orders_fn=cancel_sym_fn,
                backfill_closed_trade_fn=backfill_fn,
            )
            # Also backfill any previously pending downtime-reconciled trades from Binance history
            if exchange_positions is None and market_type == MARKET_TYPE_FUTURES and backfill_fn is not None:
                try:
                    from app.runtime.accounting import (
                        backfill_all_pending_closed_trades,
                        reconcile_db_vs_binance_income,
                    )

                    backfill_all_pending_closed_trades(session, futures_exchange=_ex_for_cancel)
                    reconcile_db_vs_binance_income(
                        session, futures_exchange=_ex_for_cancel, alert_on_mismatch=False
                    )
                except Exception:
                    pass
            # Also run SL watchdog (restore once / fail-close if missing) + audit 1 SL / 1 TP & clean confirmed orphans
            if exchange_positions is None and market_type == MARKET_TYPE_FUTURES:
                try:
                    from app.runtime.sl_watchdog import verify_and_protect_open_positions

                    wd_res = verify_and_protect_open_positions(session)
                    for sym_r in wd_res.get("restored_symbols") or []:
                        if sym_r not in report.stops_reattached:
                            report.stops_reattached.append(sym_r)
                    for sym_c in wd_res.get("closed_reduce_only_symbols") or []:
                        if sym_c not in report.fail_closed_positions:
                            report.fail_closed_positions.append(sym_c)
                except Exception:
                    pass
                try:
                    from app.api.live_market import audit_demo_exchange_orders

                    audit_res = audit_demo_exchange_orders(session, cancel_confirmed_orphans=True)
                    if audit_res.get("checked"):
                        report.order_audit = audit_res
                        report.cancelled_orphan_orders.extend(audit_res.get("cancelled_orphan_ids") or [])
                except Exception:
                    pass
            update_heartbeat(session, self.worker_name, status="reconciled", reconciled=True)
            return report
        except Exception as exc:
            err_msg = redact_text(f"Startup reconciliation failed ({market_type}): {exc}")
            record_system_log(session, "ERROR", "reconciler", err_msg)
            dispatch_alert(session, "CRITICAL", "startup_reconcile_error", err_msg)
            update_heartbeat(session, self.worker_name, status="degraded", last_error=err_msg)
            return ReconciliationReport(warnings=[err_msg])

    def _evaluate_running_bot(
        self,
        session: Session,
        bot: BotState,
        safety_decision: SafetyFilterDecision,
        timeframe: str = "1h",
        now_utc: datetime | None = None,
        executor_factory: Callable[[str], BinanceDemoExecutor] | None = None,
        account_equity: float = 10_000.0,
    ) -> dict[str, object]:
        """Execute one guarded cycle for a single running bot (signal_only or approved auto_demo)."""
        now = now_utc or datetime.now(timezone.utc)
        sym = "BTCUSDT" if bot.symbol == SCANNER_BOT_SYMBOL else bot.symbol
        batch_id = f"hourly_{now.strftime('%Y%m%dT%H%M%SZ')}"

        if bot.kill_switch_triggered:
            return {"bot": f"{bot.symbol}/{bot.market_type}", "action": "skipped_kill_switch"}

        # Cross-bot duplicate position guard: never open a second position on the same coin across bots!
        norm_sym = normalize_exchange_symbol(sym)
        existing_open = session.scalar(
            select(Trade).where(
                Trade.account_env == "demo",
                Trade.symbol == norm_sym,
                Trade.status == "open",
            )
        )
        if existing_open is not None:
            return {
                "bot": f"{bot.symbol}/{bot.market_type}",
                "action": "skipped_duplicate_open_position",
                "existing_trade_id": existing_open.id,
            }

        # Single-coin hack pause guard
        if norm_sym in (safety_decision.paused_symbols or []):
            return {
                "bot": f"{bot.symbol}/{bot.market_type}",
                "action": "paused_single_coin_hack",
            }

        # Load closed UTC candles for this bot's strictly separated (symbol, market_type)
        df = load_candles_df(session, sym, bot.market_type, timeframe)
        if len(df) < 60:
            return {
                "bot": f"{bot.symbol}/{bot.market_type}",
                "action": "skipped_insufficient_candles",
                "candles": len(df),
            }

        funding_df = (
            load_funding_rates_df(session, sym) if bot.market_type == MARKET_TYPE_FUTURES else None
        )
        mtf = compute_mtf_analysis(df, funding_df=funding_df, compute_volume_profile=False)
        latest = mtf.iloc[-1]
        close_px = float(latest["close"])
        atr_14 = float(latest["atr_14"]) if pd.notna(latest["atr_14"]) else close_px * 0.015
        bar_close_dt = pd.Timestamp(latest["close_time"]).to_pydatetime()

        active_model = (
            session.get(ModelVersion, bot.active_model_id) if bot.active_model_id else None
        )

        # Compute directional signal strictly from closed bars
        signal_int = 0
        confidence = 0.5
        if active_model is not None and Path(active_model.artifact_path).exists():
            signal_int, confidence = load_model_and_predict_latest(
                active_model.artifact_path, df, market_type=bot.market_type
            )
        else:
            # Causal MTF fallback signal strictly for signal_only observation
            signal_int = int(latest["mtf_entry_signal"])
            if bot.market_type == MARKET_TYPE_SPOT and signal_int < 0:
                signal_int = 0
            confidence = 0.6 if signal_int != 0 else 0.5

        if signal_int == 0:
            return {"bot": f"{bot.symbol}/{bot.market_type}", "action": "no_signal"}

        side = "long" if signal_int > 0 else "short"

        # 1. PAUSE from Market Safety Filter -> block NEW entries, keep existing stop-losses active!
        if safety_decision.decision == DECISION_PAUSE:
            sig_row = ScannerSignal(
                scan_batch_id=batch_id,
                symbol=bot.symbol,
                market_type=bot.market_type,
                side=side,
                expected_gross_return=confidence - 0.5,
                expected_net_return=0.0,
                estimated_cost=0.0018,
                entry_price=close_px,
                action_taken="paused_by_safety_filter",
                reason="; ".join(safety_decision.reasons),
                model_version_id=active_model.id if active_model else None,
            )
            session.add(sig_row)
            session.commit()
            return {"bot": f"{bot.symbol}/{bot.market_type}", "action": "paused_by_safety_filter"}

        # 2. signal_only mode (default) -> record signal, NEVER place orders!
        if bot.execution_mode == EXECUTION_MODE_SIGNAL_ONLY:
            sig_row = ScannerSignal(
                scan_batch_id=batch_id,
                symbol=bot.symbol,
                market_type=bot.market_type,
                side=side,
                expected_gross_return=confidence - 0.5,
                expected_net_return=confidence - 0.5,
                estimated_cost=0.0018,
                entry_price=close_px,
                action_taken="signal_only",
                reason=(
                    f"Signal recorded ({safety_decision.decision}, size_mult={safety_decision.size_multiplier}); "
                    f"bot in signal_only mode."
                ),
                model_version_id=active_model.id if active_model else None,
            )
            session.add(sig_row)
            session.commit()
            return {"bot": f"{bot.symbol}/{bot.market_type}", "action": "signal_only", "side": side}

        # 3. execution mode gate (experimental_demo_auto allowed on DEMO before model approval;
        #    standard auto_demo strictly requires active + approved_for_auto=True)
        try:
            assert_execution_mode_allowed(
                execution_mode=bot.execution_mode,
                active_model_status=active_model.status if active_model else None,
                active_model_approved_for_auto=bool(active_model.approved_for_auto)
                if active_model
                else False,
                account_env=bot.account_env,
            )
        except SafetyViolationError as exc:
            sig_row = ScannerSignal(
                scan_batch_id=batch_id,
                symbol=bot.symbol,
                market_type=bot.market_type,
                side=side,
                expected_gross_return=confidence - 0.5,
                expected_net_return=0.0,
                estimated_cost=0.0018,
                entry_price=close_px,
                action_taken="blocked_unapproved_model",
                reason=str(exc),
                model_version_id=active_model.id if active_model else None,
            )
            session.add(sig_row)
            session.commit()
            return {"bot": f"{bot.symbol}/{bot.market_type}", "action": "blocked_unapproved_model"}

        # 4. Dynamic per-coin leverage selection (for futures bots) + RiskEngine evaluation
        open_same = session.scalar(
            select(Trade).where(
                Trade.symbol == sym,
                Trade.market_type == bot.market_type,
                Trade.status == "open",
            )
        )
        day_start = bot.day_start_equity if bot.day_start_equity else account_equity
        effective_equity = account_equity * (
            0.5 if safety_decision.decision == DECISION_REDUCE else 1.0
        )

        lev_override: int | None = None
        coin_exch_max: int | None = None
        lev_reason: str | None = None
        mmr = 0.004
        ts_row = get_or_create_trading_settings(session)
        ts_dict = serialize_trading_settings(ts_row)
        allowed_ok, filter_reason = check_symbol_and_direction_allowed(ts_dict, sym, side)
        if not allowed_ok:
            sig_row = ScannerSignal(
                scan_batch_id=batch_id,
                symbol=bot.symbol,
                market_type=bot.market_type,
                side=side,
                expected_gross_return=confidence - 0.5,
                expected_net_return=0.0,
                estimated_cost=0.0018,
                entry_price=close_px,
                action_taken="skipped_by_trading_settings",
                reason=filter_reason,
                model_version_id=active_model.id if active_model else None,
            )
            session.add(sig_row)
            session.commit()
            return {"bot": f"{bot.symbol}/{bot.market_type}", "action": "skipped_by_trading_settings"}

        if bot.market_type == MARKET_TYPE_FUTURES and close_px > 0:
            atr_pct = atr_14 / close_px
            sl_dist_pct = max((atr_14 * float(ts_row.sl_atr_multiplier)) / close_px, 0.005)
            planned_notional = (effective_equity * float(ts_row.risk_per_trade_pct)) / sl_dist_pct
            bracket = get_leverage_bracket_cache().get_bracket(sym, notional_usdt=planned_notional)
            mmr = bracket.mmr
            lev_res = select_dynamic_leverage(
                symbol=sym,
                stop_loss_distance_pct=sl_dist_pct,
                atr_pct=atr_pct,
                safety_filter_decision=safety_decision.decision,
                coin_exchange_max_leverage=bracket.max_leverage,
                mmr=mmr,
                notional_usdt=planned_notional,
                manual_cap=bot.leverage if bot.leverage_mode == "manual" else None,
                leverage_mode=bot.leverage_mode,
                min_leverage=int(ts_row.min_leverage),
                max_leverage=int(ts_row.max_leverage),
            )
            if lev_res.skipped_below_min_leverage:
                sig_row = ScannerSignal(
                    scan_batch_id=batch_id,
                    symbol=bot.symbol,
                    market_type=bot.market_type,
                    side=side,
                    expected_gross_return=confidence - 0.5,
                    expected_net_return=0.0,
                    estimated_cost=0.0018,
                    entry_price=close_px,
                    selected_leverage=lev_res.selected_leverage,
                    coin_exchange_max_leverage=lev_res.coin_exchange_max_leverage,
                    leverage_reason=lev_res.leverage_reason,
                    action_taken="skipped_safe_leverage_below_min",
                    reason=lev_res.skip_reason,
                    model_version_id=active_model.id if active_model else None,
                )
                session.add(sig_row)
                session.commit()
                return {
                    "bot": f"{bot.symbol}/{bot.market_type}",
                    "action": "skipped_safe_leverage_below_min",
                }
            lev_override = lev_res.selected_leverage
            coin_exch_max = lev_res.coin_exchange_max_leverage
            lev_reason = lev_res.leverage_reason

        decision = RiskEngine().evaluate(
            session=session,
            intent=OrderIntent(
                symbol=sym,
                market_type=bot.market_type,
                side=side,
                confidence=confidence,
                model_version_id=active_model.id if active_model else None,
                strategy_name="lgbm_model" if (active_model is not None and Path(active_model.artifact_path).exists()) else "mtf_experimental_fallback",
                strategy_version=active_model.version_tag if active_model is not None else "heuristic_v1",
                timeframe=timeframe,
                entry_reason=f"Supervisor {bot.execution_mode} ({side}, score={confidence:.2f})",
            ),
            account=AccountState(
                equity=effective_equity,
                balance=effective_equity,
                day_start_equity=day_start,
                has_open_position=(open_same is not None),
                open_position_side=open_same.side if open_same else None,
            ),
            market=MarketSnapshot(price=close_px, atr_14=atr_14, maintenance_margin_rate=mmr),
            now_utc=now,
            leverage_override=lev_override,
            coin_exchange_max_leverage=coin_exch_max,
            leverage_reason=lev_reason,
            max_hold_until=now + timedelta(hours=int(ts_row.max_hold_bars)),
            enforce_execution_mode=True,
            safety_filter_decision=safety_decision.decision,
        )
        if not decision.approved:
            sig_row = ScannerSignal(
                scan_batch_id=batch_id,
                symbol=bot.symbol,
                market_type=bot.market_type,
                side=side,
                expected_gross_return=confidence - 0.5,
                expected_net_return=0.0,
                estimated_cost=0.0018,
                entry_price=close_px,
                action_taken="rejected_by_risk_engine",
                reason=decision.reason,
                model_version_id=active_model.id if active_model else None,
            )
            session.add(sig_row)
            session.commit()
            return {
                "bot": f"{bot.symbol}/{bot.market_type}",
                "action": "rejected_by_risk_engine",
                "reason": decision.reason,
            }

        # 5. Execute demo order with deterministic idempotent client_order_id + exchange SL
        if bot.market_type == MARKET_TYPE_MT5_DEMO:
            trade, _cmd = enqueue_mt5_demo_order(session, decision)
            return {
                "bot": f"{bot.symbol}/{bot.market_type}",
                "action": "enqueued_mt5_demo",
                "trade_id": trade.id,
            }

        cid = make_deterministic_client_order_id(sym, bot.market_type, bar_close_dt, side)
        executor = (
            executor_factory(bot.market_type)
            if executor_factory is not None
            else BinanceDemoExecutor(market_type=bot.market_type)
        )
        trade = executor.execute(session, decision, client_order_id=cid)
        sig_row = ScannerSignal(
            scan_batch_id=batch_id,
            symbol=bot.symbol,
            market_type=bot.market_type,
            side=side,
            expected_gross_return=confidence - 0.5,
            expected_net_return=confidence - 0.5,
            estimated_cost=0.0018,
            entry_price=trade.entry_price,
            stop_loss=trade.stop_loss,
            selected_leverage=decision.selected_leverage or decision.leverage,
            coin_exchange_max_leverage=decision.coin_exchange_max_leverage,
            leverage_reason=decision.leverage_reason,
            confidence=confidence,
            action_taken="auto_demo_executed",
            reason=f"trade_id={trade.id} stop_order_id={trade.stop_order_id}",
            model_version_id=active_model.id if active_model else None,
        )
        session.add(sig_row)
        session.commit()
        return {
            "bot": f"{bot.symbol}/{bot.market_type}",
            "action": "auto_demo_executed",
            "trade_id": trade.id,
            "stop_order_id": trade.stop_order_id,
        }

    def run_guarded_scan_cycle(
        self,
        session: Session,
        latest_candle_close_utc: datetime | None = None,
        atr_pct_14: float | None = None,
        atr_zscore_72: float | None = None,
        last_bar_abs_return: float | None = None,
        news_fetcher: Callable[[], NewsFeedSnapshot] = fetch_untrusted_news_snapshot,
        symbol: str = "PORTFOLIO",
        timeframe: str = "1h",
        now_utc: datetime | None = None,
        notify_email: bool = True,
        execute_running_bots: bool = False,
        executor_factory: Callable[[str], BinanceDemoExecutor] | None = None,
    ) -> SafetyFilterDecision:
        """Run one 24/7 safety-filter & optional running-bot scan cycle; crash-isolated."""
        now = now_utc or datetime.now(timezone.utc)
        try:
            # Infer latest candle freshness & volatility from DB if caller omitted explicit values
            if latest_candle_close_utc is None:
                latest_c = session.scalar(
                    select(Candle)
                    .where(Candle.symbol == "BTCUSDT", Candle.market_type == MARKET_TYPE_FUTURES)
                    .order_by(Candle.close_time.desc())
                )
                if latest_c is not None:
                    latest_candle_close_utc = latest_c.close_time
                    btc_df = load_candles_df(session, "BTCUSDT", MARKET_TYPE_FUTURES, "1h")
                    if len(btc_df) >= 30:
                        ind = compute_mtf_analysis(btc_df, compute_volume_profile=False)
                        last_r = ind.iloc[-1]
                        if atr_pct_14 is None and pd.notna(last_r["atr_pct_14"]):
                            atr_pct_14 = float(last_r["atr_pct_14"])
                        if atr_zscore_72 is None and pd.notna(last_r["atr_zscore_72"]):
                            atr_zscore_72 = float(last_r["atr_zscore_72"])
                        if last_bar_abs_return is None and pd.notna(last_r["ret_1"]):
                            last_bar_abs_return = abs(float(last_r["ret_1"]))

            news_snapshot = news_fetcher()
            incident_reg = load_incident_first_seen_from_db(session)
            decision = evaluate_market_safety(
                now_utc=now,
                latest_candle_close_utc=latest_candle_close_utc,
                atr_pct_14=atr_pct_14,
                atr_zscore_72=atr_zscore_72,
                last_bar_abs_return=last_bar_abs_return,
                news_snapshot=news_snapshot,
                incident_first_seen=incident_reg,
            )
            persist_and_notify_safety_decision(
                session=session,
                decision=decision,
                symbol=symbol,
                notify_email=notify_email,
            )

            if execute_running_bots:
                running_bots = list(
                    session.scalars(
                        select(BotState).where(
                            BotState.account_env == "demo",
                            BotState.running.is_(True),
                        )
                    ).all()
                )
                for bot in running_bots:
                    try:
                        if bot.symbol == "ALL_MARKET_AI":
                            from app.scanner.all_coin import (
                                ALL_MARKET_AI_TIMEFRAME,
                                run_all_market_ai_scan,
                            )

                            run_all_market_ai_scan(
                                session=session,
                                collect_candles=False,
                                timeframe=ALL_MARKET_AI_TIMEFRAME,
                                now_utc=now,
                                news_fetcher=lambda: news_snapshot,
                                executor_factory=executor_factory,
                            )
                        else:
                            self._evaluate_running_bot(
                                session=session,
                                bot=bot,
                                safety_decision=decision,
                                timeframe=timeframe,
                                now_utc=now,
                                executor_factory=executor_factory,
                            )
                    except Exception as bot_exc:
                        b_err = redact_text(
                            f"Bot cycle error ({bot.symbol}/{bot.market_type}): {bot_exc}"
                        )
                        record_system_log(session, "ERROR", "supervisor", b_err)
                        dispatch_alert(session, "CRITICAL", "bot_cycle_error", b_err)

            update_heartbeat(
                session,
                self.worker_name,
                status="running",
                last_decision=decision.decision,
                last_error=None,
            )
            return decision
        except Exception as exc:
            err_msg = redact_text(f"Supervisor scan cycle error: {exc}")
            record_system_log(session, "ERROR", "supervisor", err_msg)
            dispatch_alert(session, "CRITICAL", "supervisor_error", err_msg)
            update_heartbeat(
                session,
                self.worker_name,
                status="degraded",
                last_decision=DECISION_PAUSE,
                last_error=err_msg,
            )
            return SafetyFilterDecision(
                decision=DECISION_PAUSE,
                size_multiplier=0.0,
                reasons=[f"Supervisor fail-safe PAUSE after error: {err_msg}"],
                active_stop_losses_preserved=True,
                evaluated_at_utc=now,
            )

    def run_hourly_cycle(
        self,
        session: Session,
        collect_data: bool = True,
        candle_limit: int = 24,
        include_top30: bool = True,
        top_n: int = 40,
        news_fetcher: Callable[[], NewsFeedSnapshot] = fetch_untrusted_news_snapshot,
        executor_factory: Callable[[str], BinanceDemoExecutor] | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, object]:
        """Full hourly UTC cycle: (a) collect closed 1h data, (b) Market Safety Filter, (c) run running=True bots."""
        assert_paper_demo_mode(get_settings().trading_mode)
        collection_summary: dict[str, object] | None = None
        if collect_data:
            try:
                collection_summary = collect_latest_demo_market_data(
                    session=session,
                    candle_limit=candle_limit,
                    include_top30=include_top30,
                    top_n=top_n,
                )
            except Exception as exc:
                err_msg = redact_text(f"Hourly collection error: {exc}")
                record_system_log(session, "ERROR", "collector", err_msg)
                dispatch_alert(session, "CRITICAL", "hourly_collection_error", err_msg)
                collection_summary = {"error": err_msg}

        decision = self.run_guarded_scan_cycle(
            session=session,
            news_fetcher=news_fetcher,
            symbol="BTCUSDT",
            now_utc=now_utc,
            notify_email=True,
            execute_running_bots=True,
            executor_factory=executor_factory,
        )
        return {
            "collection": collection_summary,
            "safety_decision": decision.to_dict(),
        }

    def run_30m_auto_cycle(
        self,
        session: Session,
        collect_data: bool = True,
        shortlist_n: int = 40,
        news_fetcher: Callable[[], NewsFeedSnapshot] = fetch_untrusted_news_snapshot,
        executor_factory: Callable[[str], BinanceDemoExecutor] | None = None,
        mark_prices_override: dict[str, float] | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, object]:
        """AegisQuant v1.0 30-minute Auto Run cycle (at :01 and :31 UTC):
        1. Collect & auto-fill missing closed 30m UTC candles across eligible USDT-M coins.
        2. Automatically close open demo positions that hit SL, TP, or time limit (`max_hold_until`).
        3. Evaluate Market Safety Filter and run ALL_MARKET_AI (30m) + running bots."""
        assert_paper_demo_mode(get_settings().trading_mode)
        now = now_utc or datetime.now(timezone.utc)
        collection_summary: dict[str, object] | None = None
        if collect_data:
            try:
                collection_summary = collect_and_fill_30m_demo_data(
                    session=session,
                    shortlist_n=shortlist_n,
                )
            except Exception as exc:
                err_msg = redact_text(f"30m auto-collection error: {exc}")
                record_system_log(session, "ERROR", "collector", err_msg)
                collection_summary = {"error": err_msg}

        closed_trades = manage_open_trades_auto_close(
            session=session,
            now_utc=now,
            mark_prices_override=mark_prices_override,
            executor_factory=executor_factory,
            account_env="demo",
        )

        # Evaluate safety filter on latest closed 30m BTCUSDT candle (falling back to 1h if empty)
        latest_c = session.scalar(
            select(Candle)
            .where(
                Candle.symbol == "BTCUSDT",
                Candle.market_type == MARKET_TYPE_FUTURES,
                Candle.timeframe == "30m",
            )
            .order_by(Candle.close_time.desc())
        )
        decision = self.run_guarded_scan_cycle(
            session=session,
            latest_candle_close_utc=latest_c.close_time if latest_c else None,
            news_fetcher=news_fetcher,
            symbol="ALL_MARKET_AI",
            timeframe="30m",
            now_utc=now,
            notify_email=False,
            execute_running_bots=True,
            executor_factory=executor_factory,
        )
        col_err = collection_summary.get("error") if isinstance(collection_summary, dict) else None
        update_heartbeat(
            session,
            AUTO_30M_WORKER_NAME,
            status="degraded" if col_err else "running",
            last_decision=decision.decision,
            last_error=str(col_err) if col_err else None,
        )
        return {
            "timeframe": "30m",
            "collection": collection_summary,
            "auto_closed_trades": closed_trades,
            "safety_decision": decision.to_dict(),
        }


def collect_and_fill_30m_demo_data(
    session: Session,
    shortlist_n: int = 40,
    min_bars_target: int = 250,
    http_client: httpx.Client | None = None,
) -> dict[str, object]:
    """Auto-collect & auto-fill missing closed 30m UTC candles for eligible USDT-M perpetuals."""
    assert_paper_demo_mode(get_settings().trading_mode)
    now = datetime.now(timezone.utc)
    owns = http_client is None
    client = http_client or httpx.Client(timeout=15.0)
    summary: dict[str, Any] = {
        "timeframe": "30m",
        "collected_at_utc": now.isoformat(),
        "symbols_synced": 0,
        "backfilled_symbols": 0,
        "bars_inserted": 0,
        "gaps_repaired": 0,
        "errors": [],
    }
    try:
        from app.scanner.all_coin import fetch_and_screen_all_usdtm_perpetuals

        _, shortlist = fetch_and_screen_all_usdtm_perpetuals(
            shortlist_n=shortlist_n, now_utc=now, client=client
        )
        open_syms = list(
            session.scalars(
                select(Trade.symbol).where(
                    Trade.market_type == MARKET_TYPE_FUTURES,
                    Trade.status == "open",
                )
            ).all()
        )
        sync_symbols = list(dict.fromkeys(["BTCUSDT"] + [c.symbol for c in shortlist] + open_syms))

        for sym in sync_symbols:
            try:
                existing_cnt = int(
                    session.scalar(
                        select(func.count(Candle.open_time)).where(
                            Candle.symbol == sym,
                            Candle.market_type == MARKET_TYPE_FUTURES,
                            Candle.timeframe == "30m",
                        )
                    )
                    or 0
                )
                # Auto-fill full 500 bars if missing history; incremental 48 bars otherwise.
                limit = 500 if existing_cnt < min_bars_target else 48
                raw = fetch_binance_klines(sym, MARKET_TYPE_FUTURES, "30m", limit=limit, client=client)
                rep = ingest_candles(
                    session, raw, sym, MARKET_TYPE_FUTURES, "30m", "binance_demo_futures", now_utc=now
                )
                summary["symbols_synced"] += 1
                if existing_cnt < min_bars_target:
                    summary["backfilled_symbols"] += 1
                summary["bars_inserted"] += rep.rows_inserted
                # If gaps detected on incremental fetch, immediately run a deeper 500-bar gap fill.
                if rep.gaps_found > 0 and limit < 500:
                    fill_raw = fetch_binance_klines(
                        sym, MARKET_TYPE_FUTURES, "30m", limit=500, client=client
                    )
                    fill_rep = ingest_candles(
                        session, fill_raw, sym, MARKET_TYPE_FUTURES, "30m", "binance_demo_futures", now_utc=now
                    )
                    summary["bars_inserted"] += fill_rep.rows_inserted
                    summary["gaps_repaired"] += 1
            except Exception as exc:
                summary["errors"].append(f"{sym}: {redact_text(str(exc))}")

        # Keep BTCUSDT funding rates fresh too
        try:
            fr_raw = fetch_binance_funding_rates("BTCUSDT", limit=30, client=client)
            ingest_funding_rates(session, fr_raw, "BTCUSDT", now_utc=now)
        except Exception:
            pass
    finally:
        if owns:
            client.close()

    record_system_log(
        session,
        "INFO",
        "collector_30m",
        (
            f"30m auto-sync: {summary['symbols_synced']} symbols, +{summary['bars_inserted']} closed bars, "
            f"backfilled={summary['backfilled_symbols']}, gaps_repaired={summary['gaps_repaired']}"
        ),
    )
    return summary


def manage_open_trades_auto_close(
    session: Session,
    now_utc: datetime | None = None,
    mark_prices_override: dict[str, float] | None = None,
    executor_factory: Callable[[str], BinanceDemoExecutor] | None = None,
    account_env: str = "demo",
) -> list[dict[str, Any]]:
    """Autonomously close open positions that hit stop-loss, take-profit, or time limit (`max_hold_until`)."""
    now = now_utc or datetime.now(timezone.utc)
    open_trades = list(
        session.scalars(
            select(Trade).where(
                Trade.account_env == account_env,
                Trade.status == "open",
            )
        ).all()
    )
    if not open_trades:
        return []

    from app.api.live_market import fetch_demo_mark_prices

    fut_syms = sorted({t.symbol for t in open_trades if t.market_type == MARKET_TYPE_FUTURES})
    marks = (
        dict(mark_prices_override)
        if mark_prices_override is not None
        else (fetch_demo_mark_prices(fut_syms) if fut_syms else {})
    )

    closed_list: list[dict[str, Any]] = []
    settings = get_settings()

    for trade in open_trades:
        mark = marks.get(trade.symbol)
        if mark is None or mark <= 0:
            continue

        close_reason: str | None = None
        if trade.side == "long":
            if trade.stop_loss > 0 and mark <= trade.stop_loss:
                close_reason = "auto_stop_loss_hit"
            elif trade.take_profit and trade.take_profit > 0 and mark >= trade.take_profit:
                close_reason = "auto_take_profit_hit"
        else:
            if trade.stop_loss > 0 and mark >= trade.stop_loss:
                close_reason = "auto_stop_loss_hit"
            elif trade.take_profit and trade.take_profit > 0 and mark <= trade.take_profit:
                close_reason = "auto_take_profit_hit"

        if close_reason is None and trade.max_hold_until is not None:
            hold_until = (
                trade.max_hold_until.astimezone(timezone.utc)
                if trade.max_hold_until.tzinfo
                else trade.max_hold_until.replace(tzinfo=timezone.utc)
            )
            if now >= hold_until:
                close_reason = "auto_time_limit_exit"

        if close_reason is None:
            continue

        used_ex = False
        if executor_factory is not None:
            ex = executor_factory(trade.market_type)
            trade = ex.close_position_market(session, trade, exit_price_fallback=mark, reason=close_reason)
            used_ex = True
        elif (
            account_env == "demo"
            and trade.market_type in (MARKET_TYPE_FUTURES, MARKET_TYPE_SPOT)
            and settings.binance_demo_api_key
            and settings.binance_demo_api_secret
        ):
            try:
                ex = BinanceDemoExecutor(market_type=trade.market_type)
                trade = ex.close_position_market(session, trade, exit_price_fallback=mark, reason=close_reason)
                used_ex = True
            except Exception:
                used_ex = False

        if not used_ex:
            gross = (
                (mark - trade.entry_price) * trade.qty
                if trade.side == "long"
                else (trade.entry_price - mark) * trade.qty
            )
            notional = trade.entry_price * trade.qty
            trade.exit_price = mark
            trade.pnl = gross - float(trade.fee or 0.0) - float(trade.funding_paid or 0.0)
            trade.pnl_pct = (trade.pnl / notional) if notional > 0 else 0.0
            trade.status = "closed"
            trade.reason = close_reason
            trade.closed_at = now
            session.commit()
            session.refresh(trade)

        record_system_log(
            session,
            "INFO",
            "auto_close",
            f"Auto-closed trade #{trade.id} ({trade.symbol} {trade.side}): {close_reason} @ ${trade.exit_price:.4f}, pnl=${(trade.pnl or 0.0):.2f}",
        )
        closed_list.append(
            {
                "trade_id": trade.id,
                "symbol": trade.symbol,
                "reason": close_reason,
                "exit_price": trade.exit_price,
                "pnl": round(float(trade.pnl or 0.0), 4),
            }
        )
    return closed_list


# Public alias matching operational naming.
DemoTradingSupervisor = RuntimeSupervisor
