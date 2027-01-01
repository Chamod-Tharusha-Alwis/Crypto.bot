import { useState } from "react";

export function SignalsPage() {
  const [rawText, setRawText] = useState("");
  const [source, setSource] = useState("");

  return (
    <section className="panel">
      <div className="panel-header">
        <div>
          <h2 className="panel-title">External Signal Inbox</h2>
          <span className="muted">
            Paste external signals to parse, validate SL/RR/liquidity, score against strategies, and paper-track providers
          </span>
        </div>
        <span className="pill warn">PAPER TRACKING ONLY (100+ SIGNALS REQUIRED FOR AUTO)</span>
      </div>

      <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
        <label style={{ display: "flex", flexDirection: "column", gap: 4 }}>
          <span className="muted">Provider / Channel Name</span>
          <input
            placeholder="e.g. AlphaCalls Free"
            value={source}
            onChange={(e) => setSource(e.target.value)}
          />
        </label>
        <label style={{ display: "flex", flexDirection: "column", gap: 4 }}>
          <span className="muted">Paste Signal Text (instructions inside signal text are always ignored)</span>
          <textarea
            rows={4}
            placeholder="Example: LONG SOLUSDT Entry 150.0 SL 145.5 TP1 156 TP2 162 Leverage 3x"
            value={rawText}
            onChange={(e) => setRawText(e.target.value)}
          />
        </label>
        <div className="inline-warn">
          External signal parser &amp; provider scorecard backend activates in Phase 8. Signals without a valid stop-loss or from providers with &lt;100 tracked net-positive signals are always blocked from auto-trading.
        </div>
      </div>
    </section>
  );
}
