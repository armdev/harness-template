"""Scheduled agents (agents/schedules.yaml): a role, a request, and when to run it. Pure functions; times are UTC.

  schedules:
    - name: morning-overload        # lowercase letters, digits, dashes
      role: team-lead
      input: Who is overloaded this week and what should we move?
      daily: "08:30"                # once a day at or after this time (UTC) ...
      weekdays: true                # ... Monday to Friday only (optional)
    - name: incident-watch
      role: incident-commander
      input: What are the open incidents and what do we know that helps?
      every: 4h                     # or an interval: <number>m, h or d (at least 5m)
      enabled: false                # optional: keep it listed but never run it

A schedule is due when its time has come and it has not run for it yet; the last run is kept in the database, so a
restart neither repeats a run nor loses one (a daily run missed while the service was down runs when it is back).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path

import yaml

NAME = re.compile(r"^[a-z][a-z0-9-]{1,40}$")
EVERY = re.compile(r"^(\d{1,4})([mhd])$")
FIELDS = {"name", "role", "input", "every", "daily", "weekdays", "enabled"}
UNIT = {"m": 60, "h": 3600, "d": 86400}


@dataclass(frozen=True)
class Schedule:
    name: str
    role: str
    input: str
    every: timedelta | None = None
    daily: time | None = None
    weekdays: bool = False
    enabled: bool = True

    def when(self) -> str:
        if self.every is not None:
            return f"every {describe(self.every)}"
        return f"daily at {self.daily:%H:%M} UTC" + (", Monday to Friday" if self.weekdays else "")


def describe(d: timedelta) -> str:
    s = int(d.total_seconds())
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if s % size == 0:
            return f"{s // size}{unit}"
    return f"{s}s"


def parse(entry: object, i: int) -> Schedule:
    where = f"schedule {i} ({entry.get('name', '?') if isinstance(entry, dict) else '?'})"
    if not isinstance(entry, dict):
        raise ValueError(f"{where}: expected a mapping")
    if unknown := sorted(set(entry) - FIELDS):
        raise ValueError(f"{where}: unknown field(s) {', '.join(unknown)}")
    if not NAME.match(str(entry.get("name", ""))):
        raise ValueError(f"{where}: name must match {NAME.pattern}")
    if not NAME.match(str(entry.get("role", ""))):
        raise ValueError(f"{where}: role is the name of a role in agents/roles")
    text = entry.get("input")
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 2000:
        raise ValueError(f"{where}: input is the request, 1-2000 characters")
    if ("every" in entry) == ("daily" in entry):
        raise ValueError(f"{where}: give exactly one of `every` (e.g. 4h) and `daily` (e.g. \"08:30\")")
    every = daily = None
    if "every" in entry:
        m = EVERY.match(str(entry["every"]))
        if not m or int(m.group(1)) * UNIT[m.group(2)] < 300:
            raise ValueError(f"{where}: every is <number>m, h or d, at least 5m")
        every = timedelta(seconds=int(m.group(1)) * UNIT[m.group(2)])
    else:
        try:
            daily = datetime.strptime(str(entry["daily"]), "%H:%M").time()
        except ValueError:
            raise ValueError(f"{where}: daily is a time like \"08:30\" (UTC)") from None
    for flag in ("weekdays", "enabled"):
        if not isinstance(entry.get(flag, True), bool):
            raise ValueError(f"{where}: {flag} is true or false")
    return Schedule(entry["name"], entry["role"], text.strip(), every, daily, entry.get("weekdays", False),
                    entry.get("enabled", True))


def load(path: Path) -> tuple[dict[str, Schedule], list[str]]:
    """(schedules by name, problems). A missing file means no schedules."""
    if not path.exists():
        return {}, []
    try:
        raw = yaml.safe_load(path.read_text()) or {}
    except (OSError, yaml.YAMLError) as e:
        return {}, [f"{path.name}: {' '.join(str(e).split())}"]
    entries = raw.get("schedules", []) if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        return {}, [f"{path.name}: expected a top-level `schedules:` list"]
    found, problems = {}, []
    for i, entry in enumerate(entries):
        try:
            s = parse(entry, i)
        except ValueError as e:
            problems.append(f"{path.name}: {e}")
            continue
        if s.name in found:
            problems.append(f"{path.name}: schedule {s.name} is defined twice")
            continue
        found[s.name] = s
    return found, problems


def slot(s: Schedule, now: datetime) -> datetime | None:
    """For a daily schedule: the most recent moment it should have run at or before `now` (None: not yet today
    and nothing earlier counts, e.g. before the first weekday time)."""
    day = now.date()
    for _ in range(8):
        at = datetime.combine(day, s.daily, tzinfo=now.tzinfo)
        if at <= now and (not s.weekdays or day.weekday() < 5):
            return at
        day -= timedelta(days=1)
    return None


def due(s: Schedule, last: datetime | None, now: datetime) -> bool:
    """Should it run now, given when it last ran?"""
    if not s.enabled:
        return False
    if s.every is not None:
        return last is None or now - last >= s.every
    at = slot(s, now)
    if at is None or now - at > timedelta(hours=12):        # a daily run missed by more than half a day is skipped
        return False
    return last is None or last < at


def next_run(s: Schedule, last: datetime | None, now: datetime) -> datetime | None:
    """When it will next be due (now, if it already is); None when disabled."""
    if not s.enabled:
        return None
    if due(s, last, now):
        return now
    if s.every is not None:
        return last + s.every
    day = now.date()
    for _ in range(9):
        at = datetime.combine(day, s.daily, tzinfo=now.tzinfo)
        if at > now and (not s.weekdays or day.weekday() < 5):
            return at
        day += timedelta(days=1)
    return None
