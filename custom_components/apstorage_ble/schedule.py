"""Charge/discharge schedule from energyStrategy or getsysmode (no Home Assistant imports).

Newer firmware follows the `TMI` plans in energyStrategy (§8.2a):
  [{"E": "1", "W": [1..7], "TM": [{"T": "HHMMHHMM", "F": "1", "FI": {"P": "5000", "GC": 1}}]}]
E = enabled, F = 1 charge / 2 discharge / 3 self-consumption, P = power in W, GC = charge
from the grid, GD = discharge to the grid. A window ends after it starts, at 24:00 at most.

On older firmware getsysmode (§8.2 of the spec) holds the schedule in one of two forms:
  * `peakTime` / `valleyTime`: lists of "HHmmssHHmmss" windows, every day;
  * `schedule`: weekly plans [{"W": [1..7], "peakTime": [...], "valleyTime": [...]}],
    1 = Monday ... 7 = Sunday. When present, the flat lists are empty.
Valley windows charge the battery, peak windows discharge it. A window whose end
is before its start runs past midnight.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Any

CHARGE = "Charge"
DISCHARGE = "Discharge"

ALL_DAYS = frozenset(range(7))  # Python weekdays, 0 = Monday

# Modes in which the PCS follows the stored schedule: 0 Peak Valley, 3 Time-Based Control.
# In AI Mode (6) the AI controls the battery from the APsystems cloud in real time; the
# plan stored on the PCS does not match what it does (seen on an ELT-12: a fixed daily
# 10-minute charge window that APEMS doesn't show, while the PCS discharged outside it).
SCHEDULED_MODES = frozenset({"0", "3"})
AI_MODE = "6"


@dataclass(frozen=True)
class Window:
    """A recurring charge or discharge window."""

    kind: str               # CHARGE or DISCHARGE
    weekdays: frozenset[int]  # Python weekdays the window starts on
    start: time
    end: time

    @property
    def crosses_midnight(self) -> bool:
        return self.end <= self.start


@dataclass(frozen=True)
class Event:
    """One occurrence of a window."""

    kind: str
    start: datetime
    end: datetime


def _parse_range(value: Any) -> tuple[time, time] | None:
    """'024500121500' -> (02:45, 12:15); None for malformed or empty windows."""
    text = str(value).strip()
    if not text.isdigit() or len(text) > 12:
        return None
    text = text.zfill(12)
    try:
        start = time(int(text[0:2]), int(text[2:4]), int(text[4:6]))
        end = time(int(text[6:8]) % 24, int(text[8:10]), int(text[10:12]))
    except ValueError:
        return None
    if start == end:
        return None
    return start, end


def _weekdays(value: Any) -> frozenset[int]:
    days = set()
    for item in value or []:
        try:
            day = int(item)
        except (TypeError, ValueError):
            continue
        if 1 <= day <= 7:
            days.add(day - 1)
    return frozenset(days)


def _windows(kind: str, ranges: Any, weekdays: frozenset[int]) -> list[Window]:
    out = []
    for value in ranges or []:
        parsed = _parse_range(value)
        if parsed:
            out.append(Window(kind, weekdays, *parsed))
    return out


def schedule_windows(sysmode: dict[str, Any] | None) -> list[Window]:
    """All windows in a getsysmode payload, whatever the current mode."""
    if not sysmode:
        return []
    windows: list[Window] = []
    plans = sysmode.get("schedule")
    if isinstance(plans, list) and plans:
        for plan in plans:
            if not isinstance(plan, dict):
                continue
            days = _weekdays(plan.get("W"))
            if not days:
                continue
            windows += _windows(CHARGE, plan.get("valleyTime"), days)
            windows += _windows(DISCHARGE, plan.get("peakTime"), days)
    else:
        windows += _windows(CHARGE, sysmode.get("valleyTime"), ALL_DAYS)
        windows += _windows(DISCHARGE, sysmode.get("peakTime"), ALL_DAYS)
    return windows


def active_windows(sysmode: dict[str, Any] | None) -> list[Window]:
    """Windows the PCS follows now: none unless the mode uses the schedule."""
    if not sysmode or str(sysmode.get("mode", "")).strip() not in SCHEDULED_MODES:
        return []
    return schedule_windows(sysmode)


def strategy_windows(strategy: dict[str, Any] | None) -> list[Window]:
    """Enabled charge and discharge windows in an energyStrategy payload, whatever the mode."""
    windows: list[Window] = []
    plans = (strategy or {}).get("TMI")
    for plan in plans if isinstance(plans, list) else []:
        if not isinstance(plan, dict) or str(plan.get("E")) != "1":
            continue
        days = _weekdays(plan.get("W"))
        if not days:
            continue
        for item in plan.get("TM") or []:
            if not isinstance(item, dict):
                continue
            kind = {"1": CHARGE, "2": DISCHARGE}.get(str(item.get("F")))
            text = str(item.get("T", ""))
            if kind and len(text) == 8:
                windows += _windows(kind, [f"{text[:4]}00{text[4:]}00"], days)
    return windows


def active_strategy_windows(strategy: dict[str, Any] | None) -> list[Window]:
    """Windows the PCS follows now: only in Time-Based Control (energyStrategy mode 3)."""
    if not strategy or str(strategy.get("mode", "")).strip() != "3":
        return []
    return strategy_windows(strategy)


def build_strategy_plans(
    plans: list[dict[str, Any]],
    *,
    charge_power: int,
    discharge_power: int,
    charge_from_grid: bool,
    discharge_to_grid: bool,
) -> list[dict[str, Any]]:
    """getsysmode-style plans [{W, peakTime, valleyTime}] as energyStrategy TMI.

    Like the app, one entry per window. The app only allows windows that end after they
    start, so a window past midnight is split: until 24:00, and from 00:00 the next day.
    """
    tmi: list[dict[str, Any]] = []

    def add(days: list[int], start: str, end: str, flag: str, settings: dict[str, Any]) -> None:
        if start != end:
            tmi.append({"E": "1", "W": days, "TM": [{"T": start + end, "F": flag, "FI": dict(settings)}]})

    charge = {"P": f"{charge_power:04d}", "GC": int(charge_from_grid)}
    discharge = {"P": f"{discharge_power:04d}", "GD": int(discharge_to_grid)}
    for plan in plans:
        days = sorted(int(day) for day in plan["W"])
        for key, flag, settings in (("valleyTime", "1", charge), ("peakTime", "2", discharge)):
            for value in plan.get(key) or []:
                start, end = value[0:4], value[6:10]
                if end > start:
                    add(days, start, end, flag, settings)
                else:
                    add(days, start, "2400", flag, settings)
                    add(sorted(day % 7 + 1 for day in days), "0000", end, flag, settings)
    return tmi


def expand(
    windows: list[Window], start: datetime, end: datetime, tz: tzinfo
) -> list[Event]:
    """Occurrences overlapping [start, end), sorted by start time."""
    if not windows or end <= start:
        return []
    events: list[Event] = []
    # Start a day early to catch windows that run past midnight into the range.
    day: date = start.astimezone(tz).date() - timedelta(days=1)
    last: date = end.astimezone(tz).date()
    while day <= last:
        for window in windows:
            if day.weekday() not in window.weekdays:
                continue
            begin = datetime.combine(day, window.start, tz)
            finish_day = day + timedelta(days=1) if window.crosses_midnight else day
            finish = datetime.combine(finish_day, window.end, tz)
            if begin < end and finish > start:
                events.append(Event(window.kind, begin, finish))
        day += timedelta(days=1)
    events.sort(key=lambda event: (event.start, event.kind))
    return events


def format_window(window: Window) -> str:
    """'Charge 02:45-12:15' for logs and descriptions."""
    return f"{window.kind} {window.start:%H:%M}-{window.end:%H:%M}"
