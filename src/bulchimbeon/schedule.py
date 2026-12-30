"""When a job should have run, compared with when it did."""

from __future__ import annotations

from datetime import datetime, timedelta

from .job import Schedule

EARLY = 60  # a scheduler may start a job a few seconds early


def times_between(schedule: Schedule, after: float, until: float) -> list[float]:
    """The clock times of an at schedule in (after, until], looking back 400 days at most."""
    day = datetime.fromtimestamp(max(after, until - 400 * 86400)).date()
    last = datetime.fromtimestamp(until).date()
    found = []
    while day <= last:
        if day.weekday() in schedule.days:
            for hour, minute in schedule.at:
                moment = datetime(day.year, day.month, day.day, hour, minute).timestamp()
                if after < moment <= until:
                    found.append(moment)
        day += timedelta(days=1)
    return found


def missed(schedule: Schedule, last_start: float, now: float) -> int:
    """How many runs should have started between the last run and this one."""
    if now <= last_start:
        return 0
    if schedule.every:
        return max(0, round((now - last_start) / schedule.every) - 1)
    return max(0, len(times_between(schedule, last_start + EARLY, now + EARLY)) - 1)


def next_due(schedule: Schedule, last_start: float) -> float:
    if schedule.every:
        return last_start + schedule.every
    return times_between(schedule, last_start + EARLY, last_start + 9 * 86400)[0]


def say_length(seconds: float) -> str:
    seconds = max(0, round(seconds))
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min {seconds % 60} s" if seconds < 600 and seconds % 60 else f"{seconds // 60} min"
    hours, minutes = seconds // 3600, seconds % 3600 // 60
    if hours < 48:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    return f"{hours // 24} days"
