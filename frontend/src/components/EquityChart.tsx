import React from "react";
import type { EquityPoint } from "../api";

interface Props {
  points: EquityPoint[];
}

export const EquityChart: React.FC<Props> = ({ points }) => {
  if (!points.length) {
    return <div className="empty-state">No equity snapshots recorded yet.</div>;
  }

  const width = 760;
  const eqHeight = 160;
  const ddHeight = 80;
  const pad = 16;

  const equities = points.map((p) => p.equity);
  const minEq = Math.min(...equities);
  const maxEq = Math.max(...equities);
  const eqSpan = Math.max(maxEq - minEq, 1);

  const maxDd = Math.max(...points.map((p) => p.drawdown_pct), 0.01);

  const xAt = (idx: number) =>
    points.length === 1
      ? width / 2
      : pad + (idx / (points.length - 1)) * (width - 2 * pad);

  const eqPath = points
    .map((p, idx) => {
      const x = xAt(idx);
      const y = pad + (1 - (p.equity - minEq) / eqSpan) * (eqHeight - 2 * pad);
      return `${idx === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");

  const ddPath = points
    .map((p, idx) => {
      const x = xAt(idx);
      const y = pad + (p.drawdown_pct / maxDd) * (ddHeight - 2 * pad);
      return `${idx === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");

  const latest = points[points.length - 1];

  return (
    <div className="chart-wrap">
      <div className="chart-meta">
        <span>Latest Equity: <strong>${latest.equity.toFixed(2)}</strong></span>
        <span>Current Drawdown: <strong>{(latest.drawdown_pct * 100).toFixed(2)}%</strong></span>
        <span>Points: {points.length}</span>
      </div>
      <svg viewBox={`0 0 ${width} ${eqHeight}`} className="svg-chart">
        <path d={eqPath} fill="none" stroke="#38bdf8" strokeWidth="2.2" />
      </svg>
      <div className="chart-caption">Drawdown Curve (max {(maxDd * 100).toFixed(2)}%)</div>
      <svg viewBox={`0 0 ${width} ${ddHeight}`} className="svg-chart">
        <path d={ddPath} fill="none" stroke="#f87171" strokeWidth="2" />
      </svg>
    </div>
  );
};
