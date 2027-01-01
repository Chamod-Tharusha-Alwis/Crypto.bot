import { useState } from "react";
import { TradingSettingsPage } from "../components/TradingSettingsPage";
import { useAppData } from "../context/AppDataContext";
import { type ThemePreference, useTheme } from "../context/ThemeContext";

export function SettingsPage() {
  const { account, overview, refreshAll, handleLogout } = useAppData();
  const { preference, resolved, setPreference } = useTheme();
  const [section, setSection] = useState<"risk" | "exchange" | "profile">("risk");

  return (
    <>
      <div className="segmented" role="tablist" aria-label="Settings Sections">
        <button
          type="button"
          role="tab"
          aria-selected={section === "risk"}
          className={section === "risk" ? "seg-btn active" : "seg-btn"}
          onClick={() => setSection("risk")}
        >
          Risk &amp; Limits
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={section === "exchange"}
          className={section === "exchange" ? "seg-btn active" : "seg-btn"}
          onClick={() => setSection("exchange")}
        >
          Exchange Connection
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={section === "profile"}
          className={section === "profile" ? "seg-btn active" : "seg-btn"}
          onClick={() => setSection("profile")}
        >
          Profile &amp; Theme
        </button>
      </div>

      {section === "risk" && (
        <TradingSettingsPage
          defaultEquity={account?.margin_balance_usdt || account?.wallet_balance_usdt || 100}
          onSaved={() => void refreshAll(false)}
        />
      )}

      {section === "exchange" && (
        <section className="panel">
          <div className="panel-header">
            <h2 className="panel-title">Exchange Connection (Demo Only)</h2>
            <span className="pill ok">BINANCE DEMO LOCKED</span>
          </div>
          <div className="info-grid">
            <div className="info-box">
              <h4>Allowlisted Demo Hosts</h4>
              <div><code>demo-fapi.binance.com</code> (USDT-M Futures)</div>
              <div><code>demo-api.binance.com</code> (Spot Demo)</div>
              <div className="muted" style={{ marginTop: 6 }}>
                Mainnet execution &amp; real-money keys are permanently disabled.
              </div>
            </div>
            <div className="info-box">
              <h4>Connection Health</h4>
              <div>
                Status:{" "}
                <span className={`pill ${account?.degraded ? "warn" : "ok"}`}>
                  {account?.degraded ? "DEGRADED" : "CONNECTED"}
                </span>
              </div>
              <div className="muted" style={{ marginTop: 6 }}>
                {account?.degraded
                  ? account.degraded_reason
                  : "Demo keys loaded from server .env (never returned to browser)."}
              </div>
            </div>
          </div>
        </section>
      )}

      {section === "profile" && (
        <section className="panel">
          <div className="panel-header">
            <h2 className="panel-title">Profile, Theme &amp; Risk Disclaimer</h2>
          </div>
          <div className="info-grid">
            <div className="info-box">
              <h4>Appearance Theme</h4>
              <div className="segmented" style={{ marginTop: 6 }}>
                {(["system", "dark", "light"] as ThemePreference[]).map((pref) => (
                  <button
                    key={pref}
                    type="button"
                    className={preference === pref ? "seg-btn active" : "seg-btn"}
                    onClick={() => setPreference(pref)}
                  >
                    {pref.charAt(0).toUpperCase() + pref.slice(1)}
                  </button>
                ))}
              </div>
              <div className="muted" style={{ marginTop: 6 }}>
                Active theme: <strong>{resolved}</strong> (synced with charts and remembered locally).
              </div>
            </div>

            <div className="info-box">
              <h4>Operator Session</h4>
              <div>Mode: <strong>{overview?.mode || "paper_demo"}</strong></div>
              <div style={{ marginTop: 10 }}>
                <button type="button" className="btn-danger btn-sm" onClick={() => void handleLogout()}>
                  Sign Out &amp; Revoke Token
                </button>
              </div>
            </div>
          </div>

          <div className="inline-warn" style={{ marginTop: 12 }}>
            <strong>Risk Disclaimer:</strong> AegisQuant operates exclusively on Binance Demo / Paper accounts. Algorithmic trading carries substantial risk of loss; backtest and paper performance do not guarantee future results.
          </div>
        </section>
      )}
    </>
  );
}
