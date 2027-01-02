"""What the Agents page and Home (agents_home.py) both say of an agent, and how the one opens the other."""
import re
from datetime import datetime, timedelta, timezone

import agent_format
import agents_store
import schedules
import times

PAGE = "agents/app_agents.py"       # as the hub names it
APP_ID = "agents"
FORM_KEY = f"{APP_ID}_form"         # "new", or the id of the agent that is being edited
OPEN_KEY = f"{APP_ID}_open"         # the agent whose results are shown, while the address has ...
RESULTS = "results"                 # ... this: the browser's back button and the sidebar's link go to one without it

GOTO_KEY = f"{APP_ID}_goto"         # the agent whose card Home's link is to bring into view, once

REFRESH_S = 5                       # an agent that runs, or waits to
LOOKS_EVERY = timedelta(minutes=5)  # the runner, by its timer (aiui-agents.timer): at 9:00, 9:05 ...
SILENT = timedelta(minutes=3)       # without a step, a run is said to make no progress
STEPS = {"plan": "reading the brief", "search": "searching", "judge": "judging", "seal": "saving results"}

STATUS = {agents_store.ACTIVE: ("ok", "active"), agents_store.PAUSED: ("off", "paused"),
          agents_store.AWAY: ("warn", "paused: not unlocked for 30 days"),
          agents_store.DELETING: ("warn", "not fully deleted")}


def name_of(agent):
    return agent["name"] or f"Agent of {times.day(agent['created_at'])}"


def for_so_long(seconds):
    """"45 s", "2 min 10 s"."""
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    return f"{minutes} min {seconds} s" if minutes else f"{seconds} s"


def _silent(run, now):
    return now - (run["progress_at"] or run["started"])


def stalled(run, now):
    return bool(run["limit"] and now > run["limit"]) or _silent(run, now) >= SILENT


def progress_in_words(run, now):
    """The step that a run is at, if it is at one still."""
    at = run["progress"]
    if run["limit"] and now > run["limit"]:
        return "Run over its time limit"
    if stalled(run, now):
        return f"No progress for {_silent(run, now).total_seconds() // 60:.0f} min (step: {STEPS.get(at.get('step'), 'starting')})"
    step, count = at.get("step"), f"{at.get('n')} of {at.get('of')}"
    if step == "plan":
        said = "Reading the brief"
    elif step == "search":
        said = f"Searching {count} · {agent_format.SITES.get(at.get('source'), 'a source')}"
    elif step == "judge":
        return f"Judging {count}"
    elif step == "seal":
        return "Saving results"
    else:
        return "Running now"
    return f"{said} · {for_so_long((now - run['started']).total_seconds())}"


def clock(at):
    return times.tag(times.clock(at), at)


def next_in_words(at, now):
    """When it runs next, for where HTML is drawn: "Thu 9:00"."""
    return "within 5 minutes" if at <= now else times.tagged(at)


def schedule_in_words(schedule):
    """"every day at 9:00", in the schedule's own zone: it is named if it is not the user's."""
    said = schedules.in_words(schedule)
    if schedule["every"] == "hours" or schedule["tz"] == times.mine():
        return said
    return f"{said} ({place(schedule['tz'])} time)"


def place(tz):
    return tz.rsplit("/", 1)[-1].replace("_", " ")


def queue_in_words(run, runner, now):
    """What an agent that was asked to run waits for, for where HTML is drawn."""
    if runner["busy"]:
        return f"Queued: another run is in progress (since {clock(runner['started'])})"
    if now - max(run["queued"], runner["started"] or run["queued"]) > LOOKS_EVERY + timedelta(minutes=1):
        late = (now - run["queued"]).total_seconds() // 60
        return f"Queued {late:.0f} minutes ago: the runner " + (
            f"has not looked since {clock(runner['started'])}" if runner["started"] else "is busy, or it is not running")
    since = now - datetime.min.replace(tzinfo=timezone.utc)
    return f"Queued: waiting for the runner (next check at {clock(now + LOOKS_EVERY - since % LOOKS_EVERY)})"


def state_of(run):
    return "queued" if run["queued"] else "running" if run["running"] else None


def as_text(text):
    """A name for where Streamlit reads Markdown: shown as it was written."""
    return re.sub(r"([\\`*_{}\[\]()<>#+\-.!|~$:])", r"\\\1", " ".join(str(text).split()))
