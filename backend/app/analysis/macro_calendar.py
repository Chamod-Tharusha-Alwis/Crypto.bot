"""Official US macroeconomic release schedule (FOMC, US CPI, US Nonfarm Payrolls / Jobs) in UTC.

Used strictly by the Market Safety Filter to PAUSE new entries around scheduled high-impact releases
while keeping existing exchange stop-losses active.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone


@dataclass(frozen=True)
class MacroEvent:
    event_type: str  # "FOMC", "US_CPI", "US_JOBS"
    title: str
    release_utc: datetime


@dataclass(frozen=True)
class MacroWindowStatus:
    action: str  # "PAUSE", "REDUCE", "CLEAR"
    event: MacroEvent | None
    minutes_to_event: float | None
    reason: str


def _is_us_dst(d: date) -> bool:
    """US Daylight Saving Time: 2nd Sunday of March through 1st Sunday of November."""
    # Second Sunday in March
    mar1 = date(d.year, 3, 1)
    first_sun_mar = mar1 + timedelta(days=(6 - mar1.weekday()) % 7)
    dst_start = first_sun_mar + timedelta(days=7)
    # First Sunday in November
    nov1 = date(d.year, 11, 1)
    dst_end = nov1 + timedelta(days=(6 - nov1.weekday()) % 7)
    return dst_start <= d < dst_end


def _bls_release_utc(d: date) -> datetime:
    """BLS 8:30 AM US Eastern -> 12:30 UTC (DST) or 13:30 UTC (EST)."""
    hour = 12 if _is_us_dst(d) else 13
    return datetime(d.year, d.month, d.day, hour, 30, tzinfo=timezone.utc)


def _fomc_release_utc(d: date) -> datetime:
    """Federal Reserve FOMC statement 2:00 PM US Eastern -> 18:00 UTC (DST) or 19:00 UTC (EST)."""
    hour = 18 if _is_us_dst(d) else 19
    return datetime(d.year, d.month, d.day, hour, 0, tzinfo=timezone.utc)


# Official Federal Reserve FOMC scheduled decision dates (2025-2027)
OFFICIAL_FOMC_DATES: tuple[date, ...] = (
    # 2025
    date(2025, 1, 29), date(2025, 3, 19), date(2025, 5, 7), date(2025, 6, 18),
    date(2025, 7, 30), date(2025, 9, 17), date(2025, 10, 29), date(2025, 12, 10),
    # 2026
    date(2026, 1, 28), date(2026, 3, 18), date(2026, 4, 29), date(2026, 6, 17),
    date(2026, 7, 29), date(2026, 9, 16), date(2026, 10, 28), date(2026, 12, 9),
    # 2027
    date(2027, 1, 27), date(2027, 3, 17), date(2027, 4, 28), date(2027, 6, 16),
    date(2027, 7, 28), date(2027, 9, 15), date(2027, 10, 27), date(2027, 12, 8),
)

# Official BLS US CPI release dates (2025-2027)
OFFICIAL_CPI_DATES: tuple[date, ...] = (
    # 2025
    date(2025, 1, 15), date(2025, 2, 12), date(2025, 3, 12), date(2025, 4, 10),
    date(2025, 5, 13), date(2025, 6, 11), date(2025, 7, 15), date(2025, 8, 12),
    date(2025, 9, 11), date(2025, 10, 15), date(2025, 11, 13), date(2025, 12, 10),
    # 2026
    date(2026, 1, 13), date(2026, 2, 11), date(2026, 3, 11), date(2026, 4, 10),
    date(2026, 5, 12), date(2026, 6, 10), date(2026, 7, 14), date(2026, 8, 12),
    date(2026, 9, 11), date(2026, 10, 14), date(2026, 11, 12), date(2026, 12, 10),
    # 2027
    date(2027, 1, 13), date(2027, 2, 10), date(2027, 3, 10), date(2027, 4, 13),
    date(2027, 5, 12), date(2027, 6, 10), date(2027, 7, 14), date(2027, 8, 11),
    date(2027, 9, 14), date(2027, 10, 13), date(2027, 11, 10), date(2027, 12, 10),
)


def _official_jobs_dates(years: tuple[int, ...] = (2025, 2026, 2027)) -> list[date]:
    """BLS Employment Situation (Nonfarm Payrolls): first Friday of each month (2nd Friday if Jan 1 is Friday)."""
    out: list[date] = []
    for yr in years:
        for mo in range(1, 13):
            d1 = date(yr, mo, 1)
            first_fri = d1 + timedelta(days=(4 - d1.weekday()) % 7)
            if mo == 1 and first_fri.day == 1:
                first_fri = first_fri + timedelta(days=7)
            out.append(first_fri)
    return out


def get_official_macro_events(extra_events: list[MacroEvent] | None = None) -> list[MacroEvent]:
    """Return sorted official UTC schedule for FOMC, US CPI, and US Jobs."""
    events: list[MacroEvent] = []
    for d in OFFICIAL_FOMC_DATES:
        events.append(MacroEvent("FOMC", f"FOMC Policy Decision ({d.isoformat()})", _fomc_release_utc(d)))
    for d in OFFICIAL_CPI_DATES:
        events.append(MacroEvent("US_CPI", f"US CPI Release ({d.isoformat()})", _bls_release_utc(d)))
    for d in _official_jobs_dates():
        events.append(MacroEvent("US_JOBS", f"US Nonfarm Payrolls / Jobs ({d.isoformat()})", _bls_release_utc(d)))
    if extra_events:
        events.extend(extra_events)
    events.sort(key=lambda e: e.release_utc)
    return events


def check_macro_release_window(
    now_utc: datetime,
    pause_before_minutes: int = 60,
    pause_after_minutes: int = 60,
    reduce_before_minutes: int = 180,
    extra_events: list[MacroEvent] | None = None,
) -> MacroWindowStatus:
    """Evaluate whether `now_utc` falls near an official FOMC, US CPI, or US Jobs release."""
    now = now_utc.astimezone(timezone.utc) if now_utc.tzinfo else now_utc.replace(tzinfo=timezone.utc)
    events = get_official_macro_events(extra_events)

    nearest_upcoming: MacroEvent | None = None
    nearest_upcoming_min: float | None = None

    for ev in events:
        diff_min = (ev.release_utc - now).total_seconds() / 60.0
        # Inside PAUSE blackout: [-pause_after_minutes, +pause_before_minutes] around release
        if -pause_after_minutes <= diff_min <= pause_before_minutes:
            return MacroWindowStatus(
                action="PAUSE",
                event=ev,
                minutes_to_event=round(diff_min, 1),
                reason=f"Macro blackout ({ev.title} at {ev.release_utc.isoformat()}, delta={diff_min:+.0f}m)",
            )
        if 0 < diff_min <= reduce_before_minutes:
            return MacroWindowStatus(
                action="REDUCE",
                event=ev,
                minutes_to_event=round(diff_min, 1),
                reason=f"Pre-macro caution ({ev.title} in {diff_min:.0f}m)",
            )
        if diff_min > 0 and nearest_upcoming is None:
            nearest_upcoming = ev
            nearest_upcoming_min = round(diff_min, 1)

    return MacroWindowStatus(
        action="CLEAR",
        event=nearest_upcoming,
        minutes_to_event=nearest_upcoming_min,
        reason="No imminent FOMC, US CPI, or US Jobs release.",
    )
