"""When an agent runs next (schedules.py)."""
from datetime import datetime, timedelta, timezone

import pytest

import schedules

T = "America/Toronto"


def utc(*when):
    return datetime(*when, tzinfo=timezone.utc)


def every(kind, at="09:00", tz=T, **more):
    return schedules.checked({"every": kind, "at": at, "tz": tz, **more})


@pytest.mark.parametrize("schedule, after, then", [
    (every("hours", hours=4), utc(2027, 1, 5, 12, 3), utc(2027, 1, 5, 16, 3)),
    (every("hours", hours=24), utc(2027, 1, 5, 12), utc(2027, 1, 6, 12)),
    (every("day"), utc(2027, 1, 5, 13, 59), utc(2027, 1, 5, 14)),                   # 9:00 is 14:00 UTC in winter
    (every("day"), utc(2027, 1, 5, 14), utc(2027, 1, 6, 14)),
    (every("day", "23:30"), utc(2027, 1, 6, 3), utc(2027, 1, 6, 4, 30)),            # still the 5th there
    (every("day", tz="Europe/Paris"), utc(2027, 1, 5, 7), utc(2027, 1, 5, 8)),
    (every("week", day=3), utc(2027, 1, 5, 12), utc(2027, 1, 7, 14)),               # a Tuesday, to Thursday
    (every("week", day=1), utc(2027, 1, 5, 14), utc(2027, 1, 12, 14)),              # at the time itself: next week
    (every("month", day=28), utc(2027, 1, 28, 14), utc(2027, 2, 28, 14)),
    (every("month", day=28), utc(2027, 2, 28, 13), utc(2027, 2, 28, 14)),
    (every("month", day=1), utc(2027, 1, 31, 23), utc(2027, 2, 1, 14)),
    (every("month", day=28), utc(2027, 12, 29), utc(2028, 1, 28, 14)),
    # the clocks: on 2027-03-14 at 2:00 to 3:00, on 2027-11-07 at 2:00 back to 1:00
    (every("day"), utc(2027, 3, 13, 14), utc(2027, 3, 14, 13)),
    (every("day"), utc(2027, 11, 6, 13), utc(2027, 11, 7, 14)),
    (every("day", "02:30"), utc(2027, 3, 13, 12), utc(2027, 3, 14, 7, 30)),         # there is no 2:30: 3:30
    (every("day", "02:30"), utc(2027, 3, 14, 7, 30), utc(2027, 3, 15, 6, 30)),
    (every("day", "01:30"), utc(2027, 11, 7, 5), utc(2027, 11, 7, 5, 30)),          # there are two 1:30: the first
    (every("day", "01:30"), utc(2027, 11, 7, 5, 30), utc(2027, 11, 8, 6, 30)),      # and not the second as well
    (every("week", day=6), utc(2027, 3, 7, 14), utc(2027, 3, 14, 13)),
    (every("month", day=28), utc(2027, 2, 28, 14), utc(2027, 3, 28, 13)),
    (every("hours", hours=4), utc(2027, 3, 14, 5), utc(2027, 3, 14, 9))])           # hours are hours
def test_the_next_run(schedule, after, then):
    assert schedules.next_run(schedule, after) == then


def test_the_first_run():
    now = utc(2027, 1, 5, 12)
    assert schedules.first_run(schedules.DEFAULT, now, None) == now
    assert schedules.first_run(schedules.DEFAULT, now, now - timedelta(hours=1)) == now + timedelta(hours=3)
    assert schedules.first_run(schedules.DEFAULT, now, now - timedelta(days=9)) == now
    assert schedules.first_run(every("day"), now, now - timedelta(days=9)) == utc(2027, 1, 5, 14)


@pytest.mark.parametrize("wrong", [
    {"every": "minute"}, {}, {"every": "hours"}, {"every": "hours", "hours": 1}, {"every": "hours", "hours": 25},
    {"every": "hours", "hours": 2.5}, {"every": "hours", "hours": True}, {"every": "day"}, {"every": "day", "at": "24:00"},
    {"every": "day", "at": "9"}, {"every": "week", "at": "09:00"}, {"every": "week", "at": "09:00", "day": 7},
    {"every": "month", "at": "09:00", "day": 0}, {"every": "month", "at": "09:00", "day": 29}])
def test_what_is_no_schedule_is_refused(wrong):
    with pytest.raises(schedules.Wrong):
        schedules.checked({"tz": T, **wrong})


def test_two_hours_is_the_least_even_if_less_was_stored():
    assert schedules.checked({"every": "hours", "hours": 2, "x": 1}) == {"every": "hours", "hours": 2, "tz": T}
    assert schedules.next_run({"every": "hours", "hours": 0.1, "tz": T}, utc(2027, 1, 1)) == utc(2027, 1, 1, 2)


def test_an_unknown_time_zone_is_the_default():
    for tz in (None, "", "Mars/Base", "../etc/passwd"):
        assert schedules.checked({"every": "hours", "hours": 4, "tz": tz})["tz"] == T


def test_in_words():
    assert [schedules.in_words(s) for s in (every("hours", hours=6), every("day"), every("week", "17:05", day=3),
                                            every("month", day=22), every("month", day=11))] == [
        "every 6 hours", "every day at 9:00", "every Thursday at 17:05", "every month on the 22nd at 9:00",
        "every month on the 11th at 9:00"]
