"""Every time that the app shows, in the time zone of the signed-in user. What is stored stays in UTC.

The zone is the browser's, looked at when a session begins, unless its user chose one on the Account page; it is kept
in users/<owner>, `prefs`. A time of this week is "Wed 9:50", another "Dec 28, 14:44"; which zone that is, "EST", is only
in the title of tagged(), which a browser shows on hover.
"""
from __future__ import annotations

import html
from datetime import datetime, timedelta, timezone
from functools import cache
from zoneinfo import ZoneInfo, available_timezones

import streamlit as st

TZ = "America/Toronto"
_KEY = "_time_zone"             # {user, name, chosen} of this session
_AREAS = ("Africa/", "America/", "Antarctica/", "Asia/", "Atlantic/", "Australia/", "Europe/", "Indian/", "Pacific/", "Arctic/")
_WEEK, _HALF_A_YEAR = timedelta(days=6), timedelta(days=183)      # after 6 days a weekday could be either of two


def now() -> datetime:
    return datetime.now(timezone.utc)


# --- whose zone ------------------------------------------------------------------------------

@cache
def names() -> tuple[str, ...]:
    """The zones to choose from: places, and no bare offsets."""
    return tuple(sorted(n for n in available_timezones() if n.startswith(_AREAS))) or (TZ,)


def usable(name) -> str | None:
    """A browser that hides where it is says "UTC": that is nobody's place, and no zone here."""
    return name if name in names() else None


def of_browser() -> str | None:
    return usable(st.context.timezone)


def settle(client, user) -> None:
    """Once a session: find the user's zone, and keep the browser's if it is another than before."""
    if (st.session_state.get(_KEY) or {}).get("user") == user:
        return
    import session_store        # which imports what imports this module
    here = of_browser()
    try:
        kept = session_store.load_zone(client, user)
        stored, chosen = usable(kept.get("name")), bool(kept.get("chosen"))
        if stored and chosen:
            here = stored
        elif here and here != stored:
            session_store.save_zone(client, user, here, False)
    except Exception as e:
        print(f"[aiui:times] zone: {type(e).__name__}", flush=True)
        stored, chosen = None, False
    st.session_state[_KEY] = {"user": user, "name": here or stored or TZ, "chosen": bool(stored and chosen)}


def choose(client, user, name=None) -> str:
    """The zone that the user wants from now on; None for the browser's. Raises if it cannot be kept."""
    import session_store
    zone_, chosen = usable(name) or of_browser() or TZ, usable(name) is not None
    session_store.save_zone(client, user, zone_, chosen)
    st.session_state[_KEY] = {"user": user, "name": zone_, "chosen": chosen}
    return zone_


def mine() -> str:
    return (st.session_state.get(_KEY) or {}).get("name") or TZ


def chosen() -> bool:
    return bool((st.session_state.get(_KEY) or {}).get("chosen"))


# --- a time, in it --------------------------------------------------------------------------------

def read(value) -> datetime | None:
    """A stored time: ISO text (in UTC if it does not say), seconds since 1970, or a datetime. None if it is none."""
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value.strip())
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            value = datetime.fromtimestamp(value, timezone.utc)
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(ZoneInfo(mine()))
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        return None


def clock(value) -> str:
    """"9:05"."""
    here = read(value)
    return f"{here.hour}:{here:%M}" if here else ""


def shown(value, missing="—") -> str:
    """"Wed 9:50", or "Dec 28, 14:44" when that is not within a week."""
    here = read(value)
    if not here:
        return missing
    away = abs(here - now())
    if away < _WEEK:
        return f"{here:%a} {clock(here)}"
    year = f" {here.year}" if away > _HALF_A_YEAR and here.year != read(now()).year else ""
    return f"{here:%b} {here.day}{year}, {clock(here)}"


def day(value, missing="?") -> str:
    """"Dec 28, 2026"."""
    here = read(value)
    return f"{here:%b} {here.day}, {here.year}" if here else missing


def zone_of(value) -> str:
    """"EST" or "EDT": what the zone is called at that time."""
    here = read(value)
    return here.tzname() if here else ""


def tag(text, value) -> str:
    """This text for where HTML is drawn, with the zone's name on hover."""
    return f'<span title="{html.escape(zone_of(value))}">{html.escape(text)}</span>'


def tagged(value, missing="—") -> str:
    return tag(shown(value), value) if read(value) else missing


def in_a_file(value) -> str:
    """"2026-12-24 05:30 EST": a file is read at any time, and has nothing to hover over."""
    here = read(value)
    return f"{here:%Y-%m-%d %H:%M} {here.tzname()}" if here else ""


def today():
    return read(now()).date()


def day_ends() -> str:
    """When a day of the gateway's limits and counts ends, "19:00": it counts in UTC."""
    return clock((now() + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0))
