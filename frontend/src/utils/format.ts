export function fmtUsd(val: number | null | undefined, signed = false): string {
  const n = Number(val ?? 0);
  if (!Number.isFinite(n)) return "$0.00";
  const sign = signed && n > 0 ? "+" : n < 0 ? "-" : "";
  return `${sign}$${Math.abs(n).toLocaleString(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

export function fmtPct(val: number | null | undefined, signed = false, digits = 2): string {
  const n = Number(val ?? 0) * 100;
  if (!Number.isFinite(n)) return "0.00%";
  const sign = signed && n > 0 ? "+" : "";
  return `${sign}${n.toFixed(digits)}%`;
}

export function fmtPrice(px: number | null | undefined): string {
  if (px === null || px === undefined || !Number.isFinite(px) || px === 0) return "—";
  if (px >= 1000) return px.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  if (px >= 1) return px.toLocaleString(undefined, { minimumFractionDigits: 3, maximumFractionDigits: 4 });
  return px.toLocaleString(undefined, { minimumFractionDigits: 5, maximumFractionDigits: 6 });
}

export function fmtCompactVol(v: number): string {
  if (!Number.isFinite(v)) return "$0";
  if (v >= 1e9) return `$${(v / 1e9).toFixed(2)}B`;
  if (v >= 1e6) return `$${(v / 1e6).toFixed(1)}M`;
  if (v >= 1e3) return `$${(v / 1e3).toFixed(0)}K`;
  return `$${v.toFixed(0)}`;
}

export function fmtUtc(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  return `${d.toISOString().replace("T", " ").slice(0, 19)} UTC`;
}

export function fmtVersion(ver: string | null | undefined): string {
  if (!ver) return "";
  const clean = ver.trim();
  if (!clean) return "";
  return clean.toLowerCase().startsWith("v") ? clean : `v${clean}`;
}

export function shortSkipReason(action: string, reason: string | null | undefined): string {
  const map: Record<string, string> = {
    paused_by_safety_filter: "Paused (Safety)",
    paused_single_coin_hack: "Coin paused (hack)",
    no_trade_below_min_edge: "Below min edge",
    skipped_min_order_breaks_risk_limit: "Min order > risk",
    skipped_safe_leverage_below_min: "Safe lev < min",
    skipped_invalid_stop_loss: "Invalid SL",
    skipped_by_trading_settings: "Filtered by settings",
    skipped_duplicate_open_position: "Already open",
    blocked_by_portfolio_risk: "Portfolio cap",
    signal_only: "Signal only",
    signal_only_no_valid_model: "No valid model",
    blocked_unapproved_model: "Model unapproved",
    executed_auto_demo: "Executed (demo)",
    execution_error: "Exchange error",
    shortlisted: "Shortlisted",
    excluded: "Excluded",
  };
  if (map[action]) return map[action];
  if (reason) {
    const clean = reason.trim();
    if (clean.length <= 28) return clean;
    const cut = clean.slice(0, 28);
    const sp = cut.lastIndexOf(" ");
    return `${(sp > 12 ? cut.slice(0, sp) : cut).trim()}…`;
  }
  return action || "—";
}
