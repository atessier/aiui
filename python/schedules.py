"""How often an agent runs, whatever its kind: for the page, which asks, and the runner, which
keeps to it. Plain dates, no Streamlit and no Firestore.

A schedule is {every: "hours", hours, tz}, {every: "day", at, tz}, {every: "week", day (0 is Monday),
at, tz} or {every: "month", day, at, tz}; `at` is "09:00", in the owner's time zone `tz`.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

EVERY = {"hours": "Every few hours", "day": "Every day", "week": "Every week", "month": "Every month"}
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
HOURS_MIN, HOURS_MAX, HOURS = 2, 24, 4
DAY_MAX = 28                    # every month has it
TZ = "America/Toronto"
DEFAULT = {"every": "hours", "hours": HOURS, "tz": TZ}


class Wrong(ValueError):
    """Not a schedule; the sentence says why."""


def zone(name) -> ZoneInfo:
    try:
        return ZoneInfo(str(name))
    except Exception:           # no such zone, or no name at all
        return ZoneInfo(TZ)


def _whole(value, low, high, name):
    if type(value) is not int or not low <= value <= high:
        raise Wrong(f"{name} must be from {low} to {high}.")
    return value


def checked(said: dict) -> dict:
    """The schedule as it is stored: these fields and no others. Raises Wrong."""
    every = said.get("every")
    if every not in EVERY:
        raise Wrong("Choose how often the agent runs.")
    out = {"every": every, "tz": zone(said.get("tz")).key}
    if every == "hours":
        return {**out, "hours": _whole(said.get("hours"), HOURS_MIN, HOURS_MAX, "The number of hours")}
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", str(said.get("at") or "")):
        raise Wrong("Give the time of the run.")
    if every == "week":
        out["day"] = _whole(said.get("day"), 0, 6, "The day of the week")
    if every == "month":
        out["day"] = _whole(said.get("day"), 1, DAY_MAX, "The day of the month")
    return {**out, "at": said["at"]}


def next_run(schedule: dict, after: datetime) -> datetime:
    """When it runs next, later than `after`; in UTC. A time that the clocks skip in March is an hour
    later that day; one that they repeat in November is the first of the two."""
    if schedule["every"] == "hours":
        return after + timedelta(hours=max(HOURS_MIN, schedule["hours"]))
    tz = zone(schedule["tz"])
    here = after.astimezone(tz)
    hour, minute = map(int, schedule["at"].split(":"))
    if schedule["every"] == "month":
        year, month = here.year, here.month
        days = [here.replace(day=schedule["day"]),
                here.replace(year=year + month // 12, month=month % 12 + 1, day=schedule["day"])]
    else:
        first = (schedule["day"] - here.weekday()) % 7 if schedule["every"] == "week" else 0
        step = 7 if schedule["every"] == "week" else 1
        days = [here.date() + timedelta(days=first + n * step) for n in (0, 1)]
    for day in days:
        at = datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz).astimezone(timezone.utc)
        if at > after:
            return at
    raise AssertionError("one of two days is later")


def first_run(schedule: dict, now: datetime, last: datetime | None) -> datetime:
    """When it runs once it was made, changed or resumed: every few hours counts from its last run."""
    if schedule["every"] != "hours":
        return next_run(schedule, now)
    return max(next_run(schedule, last), now) if last else now


def in_words(schedule: dict) -> str:
    """"every 4 hours", "every Thursday at 9:00"."""
    if schedule["every"] == "hours":
        return f"every {schedule['hours']} hours"
    day = {"day": "day", "week": DAYS[schedule.get("day", 0) % 7],
           "month": f"month on the {_nth(schedule.get('day', 1))}"}[schedule["every"]]
    return f"every {day} at {schedule['at'].removeprefix('0')}"


def _nth(n) -> str:
    return f"{n}{'th' if 10 < n < 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"
