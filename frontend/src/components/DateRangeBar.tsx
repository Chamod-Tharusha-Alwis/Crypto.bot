import type { PerformanceRangePreset } from "../api";

export type DisplayTimezone = "UTC" | "Asia/Colombo";

export interface DateRangeSelection {
  range: PerformanceRangePreset;
  customStart: string; // YYYY-MM-DD
  customEnd: string;   // YYYY-MM-DD
  timezone: DisplayTimezone;
}

const QUICK_PRESETS: Array<Exclude<PerformanceRangePreset, "custom">> = [
  "1d",
  "3d",
  "7d",
  "14d",
  "30d",
  "45d",
  "60d",
  "90d",
];

/** Convert a YYYY-MM-DD date in UTC or Asia/Colombo (+05:30) to an ISO-8601 UTC string. */
export function buildIsoRangeBound(dateStr: string, tz: DisplayTimezone, isEnd: boolean): string | null {
  if (!dateStr || !/^\d{4}-\d{2}-\d{2}$/.test(dateStr)) return null;
  const offset = tz === "Asia/Colombo" ? "+05:30" : "Z";
  const timePart = isEnd ? "23:59:59" : "00:00:00";
  const d = new Date(`${dateStr}T${timePart}${offset}`);
  if (Number.isNaN(d.getTime())) return null;
  return d.toISOString();
}

export function validateCustomRange(start: string, end: string, tz: DisplayTimezone): string | null {
  if (!start || !end) return "Select both Start and End dates.";
  const sIso = buildIsoRangeBound(start, tz, false);
  const eIso = buildIsoRangeBound(end, tz, true);
  if (!sIso || !eIso) return "Invalid date value.";
  const sMs = Date.parse(sIso);
  const eMs = Date.parse(eIso);
  if (sMs > eMs) return "Start date must be on or before End date.";
  const diffDays = (eMs - sMs) / (1000 * 60 * 60 * 24);
  if (diffDays > 366) return "Custom range cannot exceed 366 days.";
  return null;
}

interface DateRangeBarProps {
  value: DateRangeSelection;
  onChange: (next: DateRangeSelection) => void;
  disabled?: boolean;
}

export function DateRangeBar({ value, onChange, disabled }: DateRangeBarProps) {
  const customError =
    value.range === "custom"
      ? validateCustomRange(value.customStart, value.customEnd, value.timezone)
      : null;

  return (
    <div className="date-range-bar">
      <div className="date-range-presets">
        {QUICK_PRESETS.map((preset) => (
          <button
            key={preset}
            type="button"
            disabled={disabled}
            className={`seg-btn ${value.range === preset ? "active" : ""}`}
            onClick={() => onChange({ ...value, range: preset })}
          >
            {preset}
          </button>
        ))}
        <button
          type="button"
          disabled={disabled}
          className={`seg-btn ${value.range === "custom" ? "active" : ""}`}
          onClick={() => onChange({ ...value, range: "custom" })}
        >
          Custom
        </button>
      </div>

      {value.range === "custom" && (
        <div className="date-range-custom">
          <label className="date-input-label">
            <span>From</span>
            <input
              type="date"
              className="input-sm"
              value={value.customStart}
              disabled={disabled}
              onChange={(e) => onChange({ ...value, customStart: e.target.value })}
            />
          </label>
          <label className="date-input-label">
            <span>To</span>
            <input
              type="date"
              className="input-sm"
              value={value.customEnd}
              disabled={disabled}
              onChange={(e) => onChange({ ...value, customEnd: e.target.value })}
            />
          </label>
        </div>
      )}

      <div className="segmented tz-toggle" title="Display & custom boundary timezone">
        {(["UTC", "Asia/Colombo"] as const).map((tz) => (
          <button
            key={tz}
            type="button"
            disabled={disabled}
            className={`seg-btn ${value.timezone === tz ? "active" : ""}`}
            onClick={() => onChange({ ...value, timezone: tz })}
          >
            {tz === "UTC" ? "UTC" : "Colombo (+5:30)"}
          </button>
        ))}
      </div>

      {customError && <div className="inline-warn" style={{ width: "100%" }}>{customError}</div>}
    </div>
  );
}
