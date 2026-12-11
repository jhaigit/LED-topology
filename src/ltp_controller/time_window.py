"""Is a time inside a rule's time window, and when does a sun-tied moment fall?

A window is a function of the current local time, never a pair of events:
the engine asks "is it inside now?", so nothing is missed by a restart, a
stalled loop or a clock change.

Times here are *wall minutes*: the reading of the local wall clock counted
in minutes as if it were UTC. Counted this way a date's midnight is an
exact number and "22:00 on Friday" is that midnight plus 1320 whatever the
clocks did that night, which is what "windows follow the wall clock" means.
"""

import calendar
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta

from ltp_controller.rules import (
    DAY_NAMES,
    MINUTES_PER_DAY,
    SUN_EVENTS,
    SUNRISE,
    TimeWindow,
    day_key,
    parse_clock,
)
from ltp_controller.sun import Polar, sun_times

SECONDS_PER_MINUTE = 60
ONE_DAY = timedelta(days=1)
# A moment or window is looked for on the dates around today as well: one
# that starts yesterday can reach into today, and a sun time moved by its
# offset (or seen from a time zone that does not fit the longitude) can
# fall on the neighbouring date.
DATES_AROUND_TODAY = (-ONE_DAY, timedelta(0), ONE_DAY)


@dataclass(frozen=True)
class SunDay:
    """The sun on one date, in wall minutes. Both None when `polar` is set."""

    sunrise: float | None
    sunset: float | None
    polar: Polar | None = None


# Gives the sun for a date. The engine passes None instead of a function
# while the controller has no location.
SunFunction = Callable[[date], SunDay]


class _NoTime:
    """A sunrise or sunset that does not happen on a date."""

    def __init__(self, name: str) -> None:
        self.name = name


# The sun was already up (for a sunrise) or already down (for a sunset)
# when the date began, and stays so.
_ALREADY = _NoTime("already")
# The sun does not rise (or set) on that date at all.
_NOT_TODAY = _NoTime("not today")


def wall_minute(local: time.struct_time) -> float:
    """The wall minute of a local time (see the module text)."""
    return calendar.timegm(local) / SECONDS_PER_MINUTE


def midnight(day: date) -> int:
    """The wall minute at which a date begins."""
    return calendar.timegm((day.year, day.month, day.day, 0, 0, 0)) // SECONDS_PER_MINUTE


def wall_date(wall: float) -> date:
    """The date a wall minute falls on."""
    return date(1970, 1, 1) + timedelta(days=math.floor(wall / MINUTES_PER_DAY))


def nearest_minute(wall: float) -> int:
    """A time rounded to the minute, as sunrise and sunset tables do."""
    return math.floor(wall + 0.5)


def format_wall(wall: float) -> str:
    """ "HH:MM" of the minute a wall time falls in."""
    minute_of_day = math.floor(wall) % MINUTES_PER_DAY
    return f"{minute_of_day // 60:02d}:{minute_of_day % 60:02d}"


def sun_day(day: date, latitude: float, longitude: float) -> SunDay:
    """The sun on a date at a place, in wall minutes of this host's time
    zone (the one part of this module that reads the process's zone)."""
    times = sun_times(day, latitude, longitude)
    if times.polar is not None or times.sunrise is None or times.sunset is None:
        return SunDay(None, None, times.polar)
    start_utc = calendar.timegm((day.year, day.month, day.day, 0, 0, 0))

    def to_wall(minutes_utc: float) -> float:
        return wall_minute(time.localtime(start_utc + minutes_utc * SECONDS_PER_MINUTE))

    return SunDay(to_wall(times.sunrise), to_wall(times.sunset))


def _no_sun(day: date) -> SunDay:
    """Stands in for the sun function of a window with clock times only,
    which never asks it anything."""
    return SunDay(None, None)


def _bound(bound: str, offset_min: float, day: date, sun: SunFunction) -> float | _NoTime:
    """The wall minute of a window bound on a date."""
    if bound not in SUN_EVENTS:
        minutes = parse_clock(bound)
        if minutes is None:
            raise ValueError(f"'{bound}' is not a time (HH:MM), sunrise or sunset")
        return midnight(day) + minutes
    today = sun(day)
    event = today.sunrise if bound == SUNRISE else today.sunset
    if today.polar is None and event is not None:
        return event + offset_min
    # Midnight sun: it "rose" before the date began and does not set on it.
    # Polar night: the other way round.
    rose_or_set_already = (bound == SUNRISE) == (today.polar is Polar.DAY)
    return _ALREADY if rose_or_set_already else _NOT_TODAY


def _span(
    window: TimeWindow, start_day: date, past_midnight: bool, sun: SunFunction
) -> tuple[float, float] | None:
    """The window that starts on a date, as (first wall minute inside, first
    wall minute after); None if it is empty on that date."""
    start = _bound(window.start, window.start_offset_min, start_day, sun)
    if start is _NOT_TODAY:
        return None
    start_min = midnight(start_day) if isinstance(start, _NoTime) else start

    end_day = start_day + ONE_DAY if past_midnight else start_day
    end = _bound(window.end, window.end_offset_min, end_day, sun)
    if end is _ALREADY:
        end_min: float = midnight(end_day)
    elif isinstance(end, _NoTime):
        end_min = midnight(end_day) + MINUTES_PER_DAY
    else:
        end_min = end
    return (start_min, end_min) if start_min < end_min else None


def in_window(
    window: TimeWindow, now: time.struct_time, sun: SunFunction | None = None
) -> bool | None:
    """Is the local time `now` inside the window?

    None means it cannot be said: the window has a sunrise or sunset bound
    and there is no `sun` function (the controller has no location), or a
    bound is unreadable (validate() refuses such a window).
    """
    if window.uses_sun() and sun is None:
        return None
    try:
        past_midnight = window.runs_past_midnight()
    except ValueError:
        return None
    now_min = wall_minute(now)
    today = date(now.tm_year, now.tm_mon, now.tm_mday)
    days = {day_key(d) for d in window.days} if window.days else None
    for shift in DATES_AROUND_TODAY:
        start_day = today + shift
        # A window belongs to the day it starts on.
        if days is not None and DAY_NAMES[start_day.weekday()] not in days:
            continue
        span = _span(window, start_day, past_midnight, sun or _no_sun)
        if span is not None and span[0] <= now_min < span[1]:
            return True
    return False


def sun_moment(at: str, offset_min: float, day: date, sun: SunFunction) -> int | None:
    """The wall minute nearest to sunrise or sunset (`at`), moved by
    `offset_min`, on the solar day `day`: the minute a published table would
    print. None where the sun does not rise or set that day: there is no
    such moment."""
    today = sun(day)
    event = today.sunrise if at == SUNRISE else today.sunset
    if today.polar is not None or event is None:
        return None
    return nearest_minute(event + offset_min)


def sun_moment_is(
    at: str, offset_min: float, days: list[str] | None, wall: int, sun: SunFunction
) -> bool:
    """Is `wall` the minute of a sun-tied schedule moment? With `days`, the
    moment belongs to the day of the sunrise or sunset it is tied to."""
    wanted = {day_key(d) for d in days} if days else None
    for shift in DATES_AROUND_TODAY:
        day = wall_date(wall) + shift
        if wanted is not None and DAY_NAMES[day.weekday()] not in wanted:
            continue
        if sun_moment(at, offset_min, day, sun) == wall:
            return True
    return False
