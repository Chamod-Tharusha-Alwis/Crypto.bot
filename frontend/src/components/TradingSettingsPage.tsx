import { FormEvent, useCallback, useEffect, useState } from "react";
import {
  type RealAccountStatus,
  type TradingPresetItem,
  type TradingSettingsData,
  type TradingSettingsHistoryItem,
  type TradingSettingsPreviewResult,
  disableRealAccount,
  enableRealAccount,
  fetchRealAccountStatus,
  fetchTradingSettings,
  previewTradingSettings,
  resetRealKillSwitch,
  triggerRealKillSwitch,
  updateTradingSettings,
} from "../api";

interface TradingSettingsPageProps {
  defaultEquity: number;
  onSaved?: () => void;
}

function parseCoinList(text: string): string[] {
  return text
    .split(/[,\s]+/)
    .map((s) => s.trim().toUpperCase())
    .filter((s) => s.length > 0);
}

function fmtUsd(v: number): string {
  return `$${v.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function fmtPx(v: number): string {
  if (v >= 1000) return v.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  if (v >= 1) return v.toLocaleString(undefined, { minimumFractionDigits: 3, maximumFractionDigits: 4 });
  return v.toLocaleString(undefined, { minimumFractionDigits: 5, maximumFractionDigits: 6 });
}

export function TradingSettingsPage({ defaultEquity, onSaved }: TradingSettingsPageProps) {
  const [saved, setSaved] = useState<TradingSettingsData | null>(null);
  const [draft, setDraft] = useState<TradingSettingsData | null>(null);
  const [presets, setPresets] = useState<TradingPresetItem[]>([]);
  const [history, setHistory] = useState<TradingSettingsHistoryItem[]>([]);
  const [realStatus, setRealStatus] = useState<RealAccountStatus | null>(null);
  const [confirmPhrase, setConfirmPhrase] = useState("");
  const [whitelistText, setWhitelistText] = useState("");
  const [blacklistText, setBlacklistText] = useState("");
  const [note, setNote] = useState("");

  // Preview inputs
  const [prevSymbol, setPrevSymbol] = useState("BTCUSDT");
  const [prevSide, setPrevSide] = useState<"long" | "short">("long");
  const [prevPrice, setPrevPrice] = useState(65000);
  const [prevAtrPct, setPrevAtrPct] = useState(1.2); // shown as %
  const [prevEquity, setPrevEquity] = useState(defaultEquity > 0 ? Math.round(defaultEquity) : 10000);
  const [prevSafety, setPrevSafety] = useState<"TRADE" | "REDUCE" | "PAUSE">("TRADE");
  const [preview, setPreview] = useState<TradingSettingsPreviewResult | null>(null);
  const [previewErr, setPreviewErr] = useState<string | null>(null);

  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [confirmAggressiveChecked, setConfirmAggressiveChecked] = useState(false);

  const loadSettings = useCallback(async () => {
    try {
      const [res, rStat] = await Promise.all([
        fetchTradingSettings(),
        fetchRealAccountStatus().catch(() => null),
      ]);
      setSaved(res.settings);
      setDraft(res.settings);
      setWhitelistText(res.settings.coin_whitelist.join(", "));
      setBlacklistText(res.settings.coin_blacklist.join(", "));
      setPresets(res.presets);
      setHistory(res.history);
      if (rStat) setRealStatus(rStat);
      if (res.settings.simulated_capital_usdt) {
        setPrevEquity(res.settings.simulated_capital_usdt);
      }
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load trading settings");
    }
  }, []);

  useEffect(() => {
    void loadSettings();
  }, [loadSettings]);

  // Live preview whenever draft or sample preview parameters change
  useEffect(() => {
    if (!draft) return;
    const ctrl = new AbortController();
    let cancelled = false;
    const handle = window.setTimeout(async () => {
      try {
        const cleanSettings: TradingSettingsData = {
          preset_name: draft.preset_name,
          sizing_profile: draft.sizing_profile ?? "standard",
          simulated_capital_usdt: draft.simulated_capital_usdt ?? 100,
          min_leverage: draft.min_leverage,
          max_leverage: draft.max_leverage,
          risk_per_trade_pct: draft.risk_per_trade_pct,
          daily_loss_limit_pct: draft.daily_loss_limit_pct,
          max_total_open_risk_pct: draft.max_total_open_risk_pct,
          max_open_trades: draft.max_open_trades,
          allowed_direction: draft.allowed_direction,
          coin_whitelist: parseCoinList(whitelistText),
          coin_blacklist: parseCoinList(blacklistText),
          min_ai_confidence: draft.min_ai_confidence,
          min_expected_net_return_pct: draft.min_expected_net_return_pct,
          sl_atr_multiplier: draft.sl_atr_multiplier,
          tp_rr_ratio: draft.tp_rr_ratio,
          max_hold_bars: draft.max_hold_bars,
        };
        const res = await previewTradingSettings(
          {
            settings: cleanSettings,
            symbol: prevSymbol.trim().toUpperCase() || "BTCUSDT",
            side: prevSide,
            entry_price: Number(prevPrice) || 65000,
            atr_pct: Math.max(0.001, (Number(prevAtrPct) || 1.2) / 100),
            account_equity: Math.max(100, Number(prevEquity) || 10000),
            safety_filter_decision: prevSafety,
          },
          ctrl.signal
        );
        if (!cancelled) {
          setPreview(res);
          setPreviewErr(null);
        }
      } catch (e) {
        if (!cancelled && !(e instanceof DOMException && e.name === "AbortError")) {
          setPreviewErr(e instanceof Error ? e.message : "Invalid settings draft");
        }
      }
    }, 180);
    return () => {
      cancelled = true;
      ctrl.abort();
      window.clearTimeout(handle);
    };
  }, [draft, whitelistText, blacklistText, prevSymbol, prevSide, prevPrice, prevAtrPct, prevEquity, prevSafety]);

  function applyPreset(p: TradingPresetItem) {
    setDraft({
      preset_name: p.preset_name,
      min_leverage: p.min_leverage,
      max_leverage: p.max_leverage,
      risk_per_trade_pct: p.risk_per_trade_pct,
      daily_loss_limit_pct: p.daily_loss_limit_pct,
      max_total_open_risk_pct: p.max_total_open_risk_pct,
      max_open_trades: p.max_open_trades,
      allowed_direction: p.allowed_direction,
      coin_whitelist: [...p.coin_whitelist],
      coin_blacklist: [...p.coin_blacklist],
      min_ai_confidence: p.min_ai_confidence,
      min_expected_net_return_pct: p.min_expected_net_return_pct,
      sl_atr_multiplier: p.sl_atr_multiplier,
      tp_rr_ratio: p.tp_rr_ratio,
      max_hold_bars: p.max_hold_bars,
    });
    setWhitelistText(p.coin_whitelist.join(", "));
    setBlacklistText(p.coin_blacklist.join(", "));
    setNotice(`Loaded "${p.label}" preset into draft. Click Save Settings to apply to new trades.`);
  }

  function updateField<K extends keyof TradingSettingsData>(key: K, value: TradingSettingsData[K]) {
    setDraft((prev) => (prev ? { ...prev, preset_name: "custom", [key]: value } : prev));
  }

  async function handleSave(e: FormEvent) {
    e.preventDefault();
    if (!draft) return;
    const switchingToAggressive =
      draft.sizing_profile === "aggressive_demo" && saved?.sizing_profile !== "aggressive_demo";
    if (switchingToAggressive) {
      if (!confirmAggressiveChecked) {
        setError("Check the worst-case loss acknowledgment box before enabling the Demo Aggressive profile.");
        return;
      }
      const w = draft.simulated_capital_usdt ?? 100;
      const ok = window.confirm(
        `CONFIRM DEMO AGGRESSIVE PROFILE ($${w.toFixed(2)} wallet):\n` +
          `• Margin/trade: 15% ($${(w * 0.15).toFixed(2)}), max 5 open ($${(w * 0.75).toFixed(2)} max margin)\n` +
          `• Worst-case loss at SL: 5% ($${(w * 0.05).toFixed(2)}) per trade\n` +
          `• Max daily loss (Kill Switch): 15% ($${(w * 0.15).toFixed(2)})\n` +
          `• Simultaneous 5-SL worst case: 25% ($${(w * 0.25).toFixed(2)})\n` +
          `• Leverage by tier (hard-capped at 5x): BTC/ETH 2–5x, Large Cap 2–5x, Mid/Meme 1–4x, Small 1–3x, lowered automatically if limits require.\n\n` +
          `Real mode remains OFF. Apply to NEW demo trades only?`
      );
      if (!ok) return;
    }

    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const payload: TradingSettingsData & { note?: string; confirm_aggressive?: boolean } = {
        ...draft,
        sizing_profile: draft.sizing_profile ?? "standard",
        confirm_aggressive: draft.sizing_profile === "aggressive_demo",
        coin_whitelist: parseCoinList(whitelistText),
        coin_blacklist: parseCoinList(blacklistText),
        note: note.trim() || undefined,
      };
      const res = await updateTradingSettings(payload);
      setSaved(res.settings);
      setDraft(res.settings);
      setConfirmAggressiveChecked(false);
      setNote("");
      setNotice(
        `Saved Trading Settings (profile=${res.settings.sizing_profile ?? "standard"}, preset=${res.settings.preset_name}). Applies to NEW trades only — ${res.history_entry.diff_summary}`
      );
      await loadSettings();
      onSaved?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save settings");
    } finally {
      setBusy(false);
    }
  }

  if (!draft) {
    return <div className="panel">Loading Trading Settings...</div>;
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
      <details className="expand-box">
        <summary>
          <strong>DEMO ONLY — New Trades Only (Max 5x Leverage):</strong> Safety rules &amp; details
        </summary>
        <p className="muted" style={{ margin: "6px 0 0" }}>
          Settings apply exclusively to new entries. Existing open positions and stop-losses are never modified.
          Safety limits always win: if safe leverage is below your minimum, the trade is SKIPPED (never raised).
          Leverage never increases dollar risk and is hard-capped at 5x on both Standard and Aggressive Demo.
        </p>
      </details>

      {error && <div className="error-bar wrap-anywhere">{error}</div>}
      {notice && <div className="notice-bar wrap-anywhere">{notice}</div>}

      {/* 0. Demo Sizing Profile (Conservative Standard default vs Aggressive Demo OFF by default) */}
      <section className="panel">
        <div className="panel-header">
          <div>
            <h2 className="panel-title">Demo Sizing Profile</h2>
            <span className="muted">
              Conservative (Standard) is default. <strong>Aggressive (Demo)</strong> is OFF by default and never available on Real accounts.
            </span>
          </div>
          <span className={`pill ${saved?.sizing_profile === "aggressive_demo" ? "warn" : "ok"}`}>
            Active: {saved?.sizing_profile === "aggressive_demo" ? "AGGRESSIVE DEMO" : "CONSERVATIVE / STANDARD"}
          </span>
        </div>

        <div className="preset-grid" style={{ gridTemplateColumns: "repeat(auto-fit, minmax(260px, 1fr))" }}>
          <button
            type="button"
            className={`preset-card ${(draft.sizing_profile ?? "standard") === "standard" ? "selected" : ""}`}
            onClick={() => {
              setDraft((d) => (d ? { ...d, sizing_profile: "standard" } : d));
              setConfirmAggressiveChecked(false);
            }}
          >
            <div className="preset-top">
              <strong>Conservative / Standard (Default)</strong>
              <span className="pill ok">DEFAULT</span>
            </div>
            <p className="muted" style={{ margin: "6px 0", textAlign: "left", whiteSpace: "normal" }}>
              Risk-first sizing (up to 1% per trade, 3% daily loss, 3% open risk, 1–5x leverage).
            </p>
          </button>

          <button
            type="button"
            className={`preset-card ${draft.sizing_profile === "aggressive_demo" ? "selected" : ""}`}
            onClick={() => {
              setDraft((d) => (d ? { ...d, sizing_profile: "aggressive_demo" } : d));
            }}
          >
            <div className="preset-top">
              <strong>Aggressive (Demo Only)</strong>
              <span className="pill warn">OFF BY DEFAULT</span>
            </div>
            <p className="muted" style={{ margin: "6px 0", textAlign: "left", whiteSpace: "normal" }}>
              15% margin/trade (max 5 open) · Hard-capped 1–5x (BTC/ETH &amp; Large Cap 2–5x, Mid/Meme 1–4x, Small 1–3x) ·
              5% max SL loss, 15% max daily loss (SL always before liquidation).
            </p>
          </button>
        </div>

        {draft.sizing_profile === "aggressive_demo" && (() => {
          const w = draft.simulated_capital_usdt ?? 100;
          return (
            <div
              className="inline-warn"
              style={{ marginTop: 12, padding: "12px 14px", border: "1px solid rgba(244, 63, 94, 0.55)" }}
            >
              <strong>Worst-Case Loss Disclosure (Wallet: {fmtUsd(w)})</strong>
              <ul style={{ margin: "6px 0 8px 18px", padding: 0, fontSize: 12 }}>
                <li>Margin per trade: <strong>{fmtUsd(w * 0.15)} (15%)</strong> · Max 5 open ({fmtUsd(w * 0.75)} max margin)</li>
                <li>Worst-case loss at Stop-Loss: <strong>-{fmtUsd(w * 0.05)} (-5.0%)</strong> per trade (after fees)</li>
                <li>Max daily loss (Kill Switch trips): <strong>-{fmtUsd(w * 0.15)} (-15.0%)</strong></li>
                <li>Worst-case if all 5 open trades hit SL simultaneously: <strong>-{fmtUsd(w * 0.25)} (-25.0%)</strong></li>
                <li>
                  <strong>Limits override tier ranges:</strong> leverage drops below tier minimum (down to 1x) or margin drops below 15% whenever needed to keep SL loss &le; 5%, stay under the exchange limit, and trigger SL well before liquidation.
                </li>
              </ul>
              {saved?.sizing_profile !== "aggressive_demo" && (
                <label style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 12, cursor: "pointer" }}>
                  <input
                    type="checkbox"
                    checked={confirmAggressiveChecked}
                    onChange={(e) => setConfirmAggressiveChecked(e.target.checked)}
                    style={{ width: "auto" }}
                  />
                  <span>
                    I understand the worst-case loss above and confirm switching <strong>DEMO ONLY</strong> new trades to Aggressive.
                  </span>
                </label>
              )}
            </div>
          );
        })()}
      </section>

      {/* 1. Presets */}
      <section className="panel">
        <div className="panel-header">
          <div>
            <h2 className="panel-title">Risk &amp; Execution Presets</h2>
            <span className="muted">
              Default is <strong>Conservative</strong>. Selecting a preset populates the form below for live preview
              before saving.
            </span>
          </div>
          <span className="pill info">Active Saved: {saved?.preset_name ?? "conservative"}</span>
        </div>
        <div className="preset-grid">
          {presets.map((p) => {
            const isSelected = draft.preset_name === p.preset_name;
            return (
              <button
                key={p.preset_name}
                type="button"
                className={`preset-card ${isSelected ? "selected" : ""}`}
                onClick={() => applyPreset(p)}
              >
                <div className="preset-top">
                  <strong>{p.label}</strong>
                  <span className="pill ok">
                    {p.min_leverage}x–{p.max_leverage}x
                  </span>
                </div>
                <p className="muted" style={{ margin: "6px 0", textAlign: "left", whiteSpace: "normal" }}>
                  {p.description}
                </p>
                <div className="preset-stats tabular">
                  <span>Risk {(p.risk_per_trade_pct * 100).toFixed(2)}%</span>
                  <span>Daily {(p.daily_loss_limit_pct * 100).toFixed(1)}%</span>
                  <span>Max {p.max_open_trades} trades</span>
                </div>
              </button>
            );
          })}
        </div>
      </section>

      {/* 2. Form + Live Preview split */}
      <div className="settings-layout">
        <form className="panel settings-form" onSubmit={handleSave}>
          <div className="panel-header">
            <h2 className="panel-title">Trading Parameters (Backend &amp; DB Validated)</h2>
            <span className="muted">Draft: {draft.preset_name}</span>
          </div>

          <div className="form-grid">
            <label>
              Simulated Demo Capital ($)
              <input
                type="number"
                min={10}
                max={1000000}
                step={10}
                value={draft.simulated_capital_usdt ?? 100}
                onChange={(e) => {
                  const v = Number(e.target.value);
                  updateField("simulated_capital_usdt", v);
                  setPrevEquity(v);
                }}
              />
            </label>
            <label>
              Min Leverage (1–5x)
              <input
                type="number"
                min={1}
                max={5}
                step={1}
                value={Math.min(5, draft.min_leverage)}
                onChange={(e) => updateField("min_leverage", Math.max(1, Math.min(5, Number(e.target.value))))}
              />
            </label>
            <label>
              Max Leverage (1–5x)
              <input
                type="number"
                min={1}
                max={5}
                step={1}
                value={Math.min(5, draft.max_leverage)}
                onChange={(e) => updateField("max_leverage", Math.max(1, Math.min(5, Number(e.target.value))))}
              />
            </label>
          </div>

          {(() => {
            const previewMatchesDraft = Boolean(
              preview &&
                preview.min_leverage === draft.min_leverage &&
                preview.max_leverage === draft.max_leverage
            );
            const levWarnings: string[] = [];
            if (previewMatchesDraft && preview?.warnings && preview.warnings.length > 0) {
              levWarnings.push(...preview.warnings);
            } else {
              if (draft.min_leverage > 5) {
                levWarnings.push(
                  `Min leverage (${draft.min_leverage}x) exceeds volatility safety caps (ATR > 1.5% caps at 5x, ATR > 4% caps at 2x, REDUCE caps at 1x). Safety always wins: trades with safe leverage < ${draft.min_leverage}x will be SKIPPED.`
                );
              } else if (draft.min_leverage > 2) {
                levWarnings.push(
                  `Min leverage (${draft.min_leverage}x) is above high-volatility (ATR > 4% -> 2x) and REDUCE (1x) safety caps — volatile or REDUCE trades will be SKIPPED.`
                );
              } else if (draft.min_leverage > 1) {
                levWarnings.push(
                  `Min leverage (${draft.min_leverage}x) exceeds the REDUCE safety cap (1x) — entries during REDUCE conditions will be SKIPPED.`
                );
              }
            }
            const exceedsCurrentCap = Boolean(
              previewMatchesDraft &&
                (preview?.min_leverage_exceeds_safety_cap ||
                  (preview && draft.min_leverage > preview.safe_leverage))
            );
            if (levWarnings.length === 0 && !exceedsCurrentCap) return null;
            return (
              <div
                className="inline-warn wrap-anywhere"
                style={{
                  marginTop: 10,
                  marginBottom: 10,
                  padding: "10px 12px",
                  borderRadius: 8,
                  border: exceedsCurrentCap
                    ? "1px solid rgba(245, 158, 11, 0.7)"
                    : "1px solid rgba(245, 158, 11, 0.35)",
                  background: exceedsCurrentCap
                    ? "rgba(245, 158, 11, 0.14)"
                    : "rgba(245, 158, 11, 0.08)",
                }}
              >
                <strong style={{ color: "#fbbf24" }}>
                  {exceedsCurrentCap
                    ? `Warning: Min Leverage (${draft.min_leverage}x) is above the current safety cap (${preview?.safe_leverage ?? 0}x)`
                    : `Safety Cap Notice (Min Leverage = ${draft.min_leverage}x)`}
                </strong>
                <ul style={{ margin: "6px 0 0 18px", padding: 0, fontSize: 12 }}>
                  {levWarnings.map((w, idx) => (
                    <li key={idx} style={{ marginBottom: 2 }}>
                      {w}
                    </li>
                  ))}
                </ul>
              </div>
            );
          })()}

          <div className="form-grid" style={{ marginTop: 10 }}>

            <label>
              Risk Per Trade % (max 1.00%)
              <input
                type="number"
                min={0.1}
                max={1.0}
                step={0.05}
                value={Number((draft.risk_per_trade_pct * 100).toFixed(3))}
                onChange={(e) => updateField("risk_per_trade_pct", Number(e.target.value) / 100)}
              />
            </label>
            <label>
              Daily Loss Limit % (max 3.00%)
              <input
                type="number"
                min={0.5}
                max={3.0}
                step={0.1}
                value={Number((draft.daily_loss_limit_pct * 100).toFixed(3))}
                onChange={(e) => updateField("daily_loss_limit_pct", Number(e.target.value) / 100)}
              />
            </label>

            <label>
              Total Open Risk % (max 3.00%)
              <input
                type="number"
                min={0.5}
                max={3.0}
                step={0.1}
                value={Number((draft.max_total_open_risk_pct * 100).toFixed(3))}
                onChange={(e) => updateField("max_total_open_risk_pct", Number(e.target.value) / 100)}
              />
            </label>
            <label>
              Max Open Trades (1–10)
              <input
                type="number"
                min={1}
                max={10}
                step={1}
                value={draft.max_open_trades}
                onChange={(e) => updateField("max_open_trades", Number(e.target.value))}
              />
            </label>

            <label>
              Allowed Direction
              <select
                value={draft.allowed_direction}
                onChange={(e) =>
                  updateField("allowed_direction", e.target.value as "both" | "long_only" | "short_only")
                }
              >
                <option value="both">Both (Long &amp; Short)</option>
                <option value="long_only">Long Only</option>
                <option value="short_only">Short Only</option>
              </select>
            </label>
            <label>
              Time Limit (Max Hold Hours, 1–168)
              <input
                type="number"
                min={1}
                max={168}
                step={1}
                value={draft.max_hold_bars}
                onChange={(e) => updateField("max_hold_bars", Number(e.target.value))}
              />
            </label>

            <label>
              Min AI Confidence % (50–95%)
              <input
                type="number"
                min={50}
                max={95}
                step={1}
                value={Number((draft.min_ai_confidence * 100).toFixed(1))}
                onChange={(e) => updateField("min_ai_confidence", Number(e.target.value) / 100)}
              />
            </label>
            <label>
              Min Expected Net Return % (0–10%)
              <input
                type="number"
                min={0}
                max={10}
                step={0.05}
                value={Number((draft.min_expected_net_return_pct * 100).toFixed(3))}
                onChange={(e) => updateField("min_expected_net_return_pct", Number(e.target.value) / 100)}
              />
            </label>

            <label>
              Stop-Loss (ATR Multiplier, 0.5–5.0x)
              <input
                type="number"
                min={0.5}
                max={5.0}
                step={0.1}
                value={draft.sl_atr_multiplier}
                onChange={(e) => updateField("sl_atr_multiplier", Number(e.target.value))}
              />
            </label>
            <label>
              Take-Profit (Reward:Risk Ratio, 1.0–6.0x)
              <input
                type="number"
                min={1.0}
                max={6.0}
                step={0.1}
                value={draft.tp_rr_ratio}
                onChange={(e) => updateField("tp_rr_ratio", Number(e.target.value))}
              />
            </label>
            <label>
              Early Exit ("Cancel If Suspicious")
              <select
                value={draft.early_exit_mode ?? "alert_only"}
                onChange={(e) =>
                  updateField("early_exit_mode", e.target.value as "off" | "alert_only" | "auto")
                }
              >
                <option value="alert_only">Alert Only (Default)</option>
                <option value="auto">Auto (Reduce-Only)</option>
                <option value="off">Off</option>
              </select>
            </label>
          </div>

          <div className="form-grid" style={{ marginTop: 10 }}>
            <label>
              Coin Whitelist (comma-separated; blank = all screened coins)
              <input
                placeholder="e.g. BTCUSDT, ETHUSDT, SOLUSDT"
                value={whitelistText}
                onChange={(e) => {
                  setWhitelistText(e.target.value);
                  setDraft((d) => (d ? { ...d, preset_name: "custom" } : d));
                }}
              />
            </label>
            <label>
              Coin Blacklist (excluded from new entries)
              <input
                placeholder="e.g. DOGEUSDT, PEPEUSDT"
                value={blacklistText}
                onChange={(e) => {
                  setBlacklistText(e.target.value);
                  setDraft((d) => (d ? { ...d, preset_name: "custom" } : d));
                }}
              />
            </label>
          </div>

          <label style={{ marginTop: 10, display: "flex", flexDirection: "column", gap: 5 }}>
            Change Note (optional audit reason)
            <input
              placeholder="e.g. Tightened risk ahead of FOMC week"
              value={note}
              onChange={(e) => setNote(e.target.value)}
            />
          </label>

          <div style={{ display: "flex", gap: 8, marginTop: 14, flexWrap: "wrap" }}>
            <button type="submit" className="btn-emerald" disabled={busy}>
              {busy ? "Saving..." : "Save Settings (New Trades Only)"}
            </button>
            <button
              type="button"
              className="btn-ghost"
              disabled={busy}
              onClick={() => {
                if (saved) {
                  setPreview(null);
                  setPreviewErr(null);
                  setDraft({ ...saved });
                  setPrevEquity(saved.simulated_capital_usdt ?? 100);
                  setWhitelistText(saved.coin_whitelist.join(", "));
                  setBlacklistText(saved.coin_blacklist.join(", "));
                  setNotice("Draft reset to saved values.");
                }
              }}
            >
              Reset Draft
            </button>
          </div>
        </form>

        {/* Live Safety Preview */}
        <section className="panel preview-panel">
          <div className="panel-header">
            <div>
              <h2 className="panel-title">Live Trade Safety Preview</h2>
              <span className="muted">Tests your draft before saving</span>
            </div>
            {preview && (
              <span className={`pill ${preview.would_skip ? "danger" : "ok"}`}>
                {preview.would_skip ? "SKIPPED BY SAFETY" : `READY · ${preview.selected_leverage}x`}
              </span>
            )}
          </div>

          <div className="form-grid" style={{ marginBottom: 12 }}>
            <label>
              Sample Coin
              <input value={prevSymbol} onChange={(e) => setPrevSymbol(e.target.value.toUpperCase())} />
            </label>
            <label>
              Side
              <select value={prevSide} onChange={(e) => setPrevSide(e.target.value as "long" | "short")}>
                <option value="long">LONG</option>
                <option value="short">SHORT</option>
              </select>
            </label>
            <label>
              Entry Price ($)
              <input
                type="number"
                step="any"
                value={prevPrice}
                onChange={(e) => setPrevPrice(Number(e.target.value))}
              />
            </label>
            <label>
              Hourly ATR %
              <input
                type="number"
                step="0.1"
                min="0.1"
                max="20"
                value={prevAtrPct}
                onChange={(e) => setPrevAtrPct(Number(e.target.value))}
              />
            </label>
            <label>
              Demo Equity ($)
              <input
                type="number"
                step="100"
                min="100"
                value={prevEquity}
                onChange={(e) => setPrevEquity(Number(e.target.value))}
              />
            </label>
            <label>
              Safety Filter State
              <select
                value={prevSafety}
                onChange={(e) => setPrevSafety(e.target.value as "TRADE" | "REDUCE" | "PAUSE")}
              >
                <option value="TRADE">TRADE</option>
                <option value="REDUCE">REDUCE (1x cap)</option>
                <option value="PAUSE">PAUSE (No Entries)</option>
              </select>
            </label>
          </div>

          {previewErr && <div className="error-bar wrap-anywhere">{previewErr}</div>}

          {preview && !previewErr && (
            <div className="preview-results tabular">
              {preview.would_skip && preview.skip_reason && (
                <div className="error-bar wrap-anywhere" style={{ marginBottom: 10 }}>
                  <strong>Trade Skipped:</strong> {preview.skip_reason}
                </div>
              )}
              {preview.min_leverage_exceeds_safety_cap && (
                <div className="inline-warn wrap-anywhere" style={{ marginBottom: 10 }}>
                  <strong>Min Leverage Above Safety Cap:</strong> Safe cap is{" "}
                  <strong>{preview.safe_leverage}x</strong>, below your min leverage (
                  <strong>{preview.min_leverage}x</strong>). Safety limits always win — trade is
                  SKIPPED (never raised).
                </div>
              )}

              <div className="preview-metrics-grid">
                <div className="preview-metric">
                  <span className="muted">Picked / Safe Leverage</span>
                  <strong>
                    {preview.selected_leverage}x / {preview.coin_exchange_max_leverage}x exch max
                  </strong>
                  <span className="lev-sub">
                    Range: {preview.min_leverage}x–{preview.max_leverage}x
                  </span>
                </div>
                <div className="preview-metric">
                  <span className="muted">Isolated Margin Required</span>
                  <strong>{fmtUsd(preview.isolated_margin_required_usdt)}</strong>
                  <span className="lev-sub">Notional: {fmtUsd(preview.notional_usdt)}</span>
                </div>
                <div className="preview-metric">
                  <span className="muted">Max Dollar Loss (Fixed)</span>
                  <strong className="neg">
                    -{fmtUsd(preview.max_loss_usdt)} ({(preview.max_loss_pct * 100).toFixed(2)}%)
                  </strong>
                  <span className="lev-sub">Invariant to leverage</span>
                </div>
                <div className="preview-metric">
                  <span className="muted">Est. Isolated Liquidation</span>
                  <strong className="warn">${fmtPx(preview.liquidation_price)}</strong>
                  <span className="lev-sub">
                    SL→Liq buffer: {(preview.sl_to_liq_buffer_pct * 100).toFixed(2)}%
                  </span>
                </div>
                <div className="preview-metric">
                  <span className="muted">Stop-Loss / Take-Profit</span>
                  <strong>
                    ${fmtPx(preview.stop_loss_price)} / ${fmtPx(preview.take_profit_price)}
                  </strong>
                  <span className="lev-sub">Time limit: {preview.max_hold_bars}h</span>
                </div>
                <div className="preview-metric">
                  <span className="muted">Position Size</span>
                  <strong>
                    {preview.position_qty.toFixed(4)} {preview.symbol.replace("USDT", "")}
                  </strong>
                  <span className="lev-sub">Entry ${fmtPx(preview.entry_price)}</span>
                </div>
              </div>

              <div className="info-box" style={{ marginTop: 10 }}>
                <h4>Leverage &amp; Safety Breakdown</h4>
                <div className="muted wrap-anywhere">{preview.leverage_reason}</div>
              </div>
            </div>
          )}
        </section>
      </div>

      {/* 3. Settings Change History */}
      <section className="panel">
        <div className="panel-header">
          <h2 className="panel-title">Settings Change History ({history.length})</h2>
          <span className="muted">Immutable audit trail stored in PostgreSQL</span>
        </div>
        <div className="table-scroll">
          <table className="tabular">
            <thead>
              <tr>
                <th>Time</th>
                <th>Operator</th>
                <th>Preset</th>
                <th>Changes</th>
                <th>Note</th>
              </tr>
            </thead>
            <tbody>
              {history.map((h) => (
                <tr key={h.id}>
                  <td>{h.changed_at ? new Date(h.changed_at).toLocaleString() : "—"}</td>
                  <td><strong>{h.changed_by}</strong></td>
                  <td><span className="pill info">{h.preset_name}</span></td>
                  <td className="reason-cell">{h.diff_summary}</td>
                  <td className="reason-cell">{h.note || "—"}</td>
                </tr>
              ))}
              {history.length === 0 && (
                <tr>
                  <td colSpan={5} className="muted" style={{ textAlign: "center", padding: 14 }}>
                    No settings history recorded yet.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>
      {/* 4. Real Account Readiness Gate (OFF by default) */}
      {realStatus && (
        <section className="panel" style={{ borderColor: realStatus.enabled ? "rgba(244,63,94,0.65)" : undefined }}>
          <div className="panel-header">
            <div>
              <h2 className="panel-title">Real Account Gate (OFF by Default — $100 Hard Cap)</h2>
              <span className="muted">
                Separate keys &amp; DB records. Requires approved model, 90-day profitable demo history after costs,
                withdrawal-disabled API keys, and explicit confirmation. Max 2 open trades · 1% risk · 3% daily loss · 20x max · isolated SL.
              </span>
            </div>
            <span className={`pill ${realStatus.enabled ? "danger" : "idle"}`}>
              {realStatus.enabled ? "REAL ENABLED" : "REAL OFF"}
            </span>
          </div>

          <div className="preview-metrics-grid" style={{ marginBottom: 12 }}>
            {Object.entries(realStatus.gates).map(([k, g]) => (
              <div key={k} className="preview-metric">
                <span className="muted">{k.replace(/_/g, " ").toUpperCase()}</span>
                <strong className={g.passed ? "pos" : "neg"}>{g.passed ? "PASS" : "BLOCKED"}</strong>
                <span className="lev-sub">{g.reason}</span>
              </div>
            ))}
          </div>

          <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
            {!realStatus.enabled ? (
              <>
                <input
                  style={{ minWidth: 280 }}
                  placeholder={`Type: ${realStatus.required_confirm_phrase}`}
                  value={confirmPhrase}
                  onChange={(e) => setConfirmPhrase(e.target.value)}
                />
                <button
                  type="button"
                  className="btn-danger"
                  disabled={busy || !realStatus.can_enable_on_confirm}
                  onClick={async () => {
                    setBusy(true);
                    setError(null);
                    try {
                      await enableRealAccount(confirmPhrase);
                      setConfirmPhrase("");
                      setNotice("Real Account enabled after passing all 6 safety gates.");
                      await loadSettings();
                    } catch (e) {
                      setError(e instanceof Error ? e.message : "Failed to enable Real Account");
                    } finally {
                      setBusy(false);
                    }
                  }}
                >
                  Confirm &amp; Enable Real Account
                </button>
              </>
            ) : (
              <button
                type="button"
                className="btn-ghost"
                disabled={busy}
                onClick={async () => {
                  setBusy(true);
                  await disableRealAccount();
                  setNotice("Real Account disabled.");
                  await loadSettings();
                  setBusy(false);
                }}
              >
                Disable Real Account
              </button>
            )}

            {!realStatus.kill_switch_triggered ? (
              <button
                type="button"
                className="btn-danger"
                disabled={busy}
                onClick={async () => {
                  setBusy(true);
                  await triggerRealKillSwitch("manual_dashboard_real_kill");
                  setNotice("Real Account kill switch triggered.");
                  await loadSettings();
                  setBusy(false);
                }}
              >
                Real Kill Switch
              </button>
            ) : (
              <button
                type="button"
                className="btn-ghost"
                disabled={busy}
                onClick={async () => {
                  setBusy(true);
                  await resetRealKillSwitch();
                  setNotice("Real Account kill switch reset (Real Account remains OFF).");
                  await loadSettings();
                  setBusy(false);
                }}
              >
                Reset Real Kill Switch
              </button>
            )}
          </div>
        </section>
      )}
    </div>
  );
}
