"""Schedules: the shipped file is valid, a schedule is due once per time, restarts neither repeat nor lose a run."""
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

import pytest

import roles
import schedules
from schedules import Schedule

AGENTS = Path(__file__).resolve().parents[3] / "agents"
MON = datetime(2030, 1, 7, tzinfo=UTC)                           # a Monday, 00:00


def at(day, hhmm):
    h, m = map(int, hhmm.split(":"))
    return MON + timedelta(days=day, hours=h, minutes=m)


def test_shipped_schedules_are_valid_and_name_existing_roles():
    found, problems = schedules.load(AGENTS / "schedules.yaml")
    known, _ = roles.load(AGENTS / "roles")
    assert problems == [] and "morning-overload" in found
    assert all(s.role in known for s in found.values())
    assert found["morning-overload"].when() == "daily at 08:30 UTC, Monday to Friday"
    assert found["incident-watch"].when() == "every 4h" and not found["incident-watch"].enabled


def test_interval_schedule():
    s = Schedule("x", "r", "i", every=timedelta(hours=4))
    assert schedules.due(s, None, at(0, "10:00"))
    assert not schedules.due(s, at(0, "10:00"), at(0, "13:59")) and schedules.due(s, at(0, "10:00"), at(0, "14:00"))
    assert schedules.next_run(s, at(0, "10:00"), at(0, "11:00")) == at(0, "14:00")
    assert not schedules.due(Schedule("x", "r", "i", every=timedelta(hours=4), enabled=False), None, at(0, "10:00"))


def test_daily_schedule_runs_once_per_day_and_catches_up_after_a_restart():
    s = Schedule("x", "r", "i", daily=time(8, 30))
    assert not schedules.due(s, at(-1, "08:30"), at(0, "08:29"))
    assert schedules.due(s, at(-1, "08:30"), at(0, "08:30"))
    assert not schedules.due(s, at(0, "08:30"), at(0, "17:00"))       # already ran today
    assert schedules.due(s, at(-1, "08:31"), at(0, "11:00"))          # the service was down at 08:30
    assert not schedules.due(s, at(-2, "08:30"), at(0, "07:00"))      # yesterday's run was missed by too long
    assert schedules.due(s, None, at(0, "09:00")) and not schedules.due(s, None, at(0, "23:00"))
    assert schedules.next_run(s, at(0, "08:30"), at(0, "09:00")) == at(1, "08:30")


def test_weekdays_only():
    s = Schedule("x", "r", "i", daily=time(8, 30), weekdays=True)
    assert schedules.due(s, at(3, "08:30"), at(4, "08:30"))            # Friday
    assert not schedules.due(s, at(4, "08:30"), at(5, "09:00")) and not schedules.due(s, at(4, "08:30"), at(6, "09:00"))
    assert schedules.due(s, at(4, "08:30"), at(7, "08:30"))            # Monday
    assert schedules.next_run(s, at(4, "08:30"), at(5, "09:00")) == at(7, "08:30")


@pytest.mark.parametrize("entry,why", [
    ("{name: a-b, role: r1, input: x}", "exactly one"),
    ("{name: a-b, role: r1, input: x, every: 4h, daily: '08:00'}", "exactly one"),
    ("{name: a-b, role: r1, input: x, every: 1m}", "at least 5m"),
    ("{name: a-b, role: r1, input: x, every: soon}", "at least 5m"),
    ("{name: a-b, role: r1, input: x, daily: '25:00'}", "time like"),
    ("{name: Bad, role: r1, input: x, every: 1h}", "name must"),
    ("{name: a-b, role: r1, every: 1h}", "input"),
    ("{name: a-b, role: r1, input: x, every: 1h, cron: '* * *'}", "unknown field"),
    ("{name: a-b, role: r1, input: x, every: 1h, enabled: maybe}", "enabled"),
])
def test_bad_entries_are_reported_and_the_rest_load(tmp_path, entry, why):
    p = tmp_path / "schedules.yaml"
    p.write_text(f"schedules:\n  - {entry}\n  - {{name: good, role: r1, input: x, every: 1h}}\n")
    found, problems = schedules.load(p)
    assert list(found) == ["good"] and len(problems) == 1 and why in problems[0]


def test_missing_or_broken_file(tmp_path):
    assert schedules.load(tmp_path / "none.yaml") == ({}, [])
    p = tmp_path / "schedules.yaml"
    p.write_text("schedules: 3")
    assert schedules.load(p)[1] == ["schedules.yaml: expected a top-level `schedules:` list"]
    twice = "  - {name: a-b, role: r1, input: x, every: 1h}\n"
    p.write_text("schedules:\n" + twice + twice)
    found, problems = schedules.load(p)
    assert list(found) == ["a-b"] and "defined twice" in problems[0]
