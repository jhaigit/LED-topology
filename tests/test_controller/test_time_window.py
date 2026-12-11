"""Time windows: inside or outside, for clock times and for sun bounds given
by a stand-in sun function; and what validate() refuses."""

import time
from datetime import date

import pytest
import yaml

from ltp_controller.rules import TimeWindow
from ltp_controller.sun import Polar
from ltp_controller.time_window import (
    SunDay,
    format_wall,
    in_window,
    midnight,
    sun_moment,
    sun_moment_is,
    wall_date,
    wall_minute,
)

# 2026-12-10 is a Thursday.
THU, FRI, SAT, SUN, MON = "2026-12-10", "2026-12-11", "2026-12-12", "2026-12-13", "2026-12-14"


def at(day: str, clock: str) -> time.struct_time:
    return time.strptime(f"{day} {clock}", "%Y-%m-%d %H:%M:%S")


def fixed_sun(sunrise: str, sunset: str):
    """A sun that rises and sets at the same clock times every day."""

    def sun(day: date) -> SunDay:
        h, m = map(int, sunrise.split(":"))
        rise = midnight(day) + h * 60 + m
        h, m = map(int, sunset.split(":"))
        return SunDay(rise, midnight(day) + h * 60 + m)

    return sun


def polar(kind: Polar):
    return lambda day: SunDay(None, None, kind)


def window(start, end, **more) -> TimeWindow:
    return TimeWindow.from_dict({"from": start, "to": end, **more})


# --- clock times ---------------------------------------------------------------------

SAME_DAY = [
    ("08:59:59", False),  # just before "from"
    ("09:00:00", True),  # "from" is inside
    ("12:00:00", True),
    ("16:59:59", True),
    ("17:00:00", False),  # "to" is the first moment outside
    ("23:00:00", False),
    ("00:00:00", False),
]


@pytest.mark.parametrize("clock, inside", SAME_DAY)
def test_a_window_within_one_day(clock, inside):
    assert in_window(window("09:00", "17:00"), at(THU, clock)) is inside


PAST_MIDNIGHT = [
    (THU, "21:59:59", False),
    (THU, "22:00:00", True),
    (THU, "23:59:59", True),
    (FRI, "00:00:00", True),  # the tail of Thursday's window
    (FRI, "05:59:59", True),
    (FRI, "06:00:00", False),
    (FRI, "12:00:00", False),
]


@pytest.mark.parametrize("day, clock, inside", PAST_MIDNIGHT)
def test_a_window_that_runs_past_midnight(day, clock, inside):
    assert in_window(window("22:00", "06:00"), at(day, clock)) is inside


def test_whether_a_window_runs_past_midnight_is_read_from_its_bounds():
    assert window("22:00", "06:00").runs_past_midnight()
    assert window("sunset", "sunrise").runs_past_midnight()
    assert not window("sunrise", "sunset").runs_past_midnight()
    assert not window("sunset", "23:30").runs_past_midnight()
    assert not window("09:00", "17:00").runs_past_midnight()


DAYS = [
    (FRI, "23:00:00", True),  # Friday evening
    (SAT, "03:00:00", True),  # ...into Saturday morning: the window began on Friday
    (SAT, "23:00:00", False),  # Saturday's own window is not in the list
    (SUN, "03:00:00", False),
    (FRI, "03:00:00", False),  # the tail of Thursday's window, and Thursday is not listed
    (THU, "23:00:00", False),
]


@pytest.mark.parametrize("day, clock, inside", DAYS)
def test_a_window_belongs_to_the_day_it_starts_on(day, clock, inside):
    assert in_window(window("22:00", "06:00", days=["fri"]), at(day, clock)) is inside


def test_days_on_a_window_within_one_day():
    weekdays = window("09:00", "17:00", days=["Mon", "tue", "wed", "thursday", "fri"])
    assert in_window(weekdays, at(THU, "12:00:00")) is True
    assert in_window(weekdays, at(SAT, "12:00:00")) is False
    assert in_window(weekdays, at(MON, "12:00:00")) is True


# --- sun bounds ------------------------------------------------------------------------

WINTER = fixed_sun("08:10", "16:20")

NIGHT = [
    (THU, "16:19:59", False),
    (THU, "16:20:00", True),
    (FRI, "02:00:00", True),
    (FRI, "08:09:59", True),
    (FRI, "08:10:00", False),
    (FRI, "12:00:00", False),
]


@pytest.mark.parametrize("day, clock, inside", NIGHT)
def test_sunset_to_sunrise(day, clock, inside):
    assert in_window(window("sunset", "sunrise"), at(day, clock), WINTER) is inside


def test_sunrise_to_sunset():
    daytime = window("sunrise", "sunset")
    assert in_window(daytime, at(THU, "08:09:59"), WINTER) is False
    assert in_window(daytime, at(THU, "08:10:00"), WINTER) is True
    assert in_window(daytime, at(THU, "16:19:59"), WINTER) is True
    assert in_window(daytime, at(THU, "16:20:00"), WINTER) is False


def test_offsets_move_a_sun_bound():
    evening = window("sunset", "23:30", from_offset_min=-20)
    assert in_window(evening, at(THU, "15:59:59"), WINTER) is False
    assert in_window(evening, at(THU, "16:00:00"), WINTER) is True
    late = window("sunset", "sunrise", from_offset_min=30, to_offset_min=-45)
    assert in_window(late, at(THU, "16:49:59"), WINTER) is False
    assert in_window(late, at(THU, "16:50:00"), WINTER) is True
    assert in_window(late, at(FRI, "07:24:59"), WINTER) is True
    assert in_window(late, at(FRI, "07:25:00"), WINTER) is False


def test_an_offset_can_carry_a_bound_past_midnight():
    # Sunset at 21:30, and five hours after it: 02:30 the next morning.
    summer = fixed_sun("03:30", "21:30")
    after_dark = window("sunset", "sunset", to_offset_min=300)
    assert in_window(after_dark, at(THU, "21:30:00"), summer) is True
    assert in_window(after_dark, at(FRI, "02:29:59"), summer) is True
    assert in_window(after_dark, at(FRI, "02:30:00"), summer) is False


def test_sunset_to_a_clock_time_is_empty_on_a_day_the_sun_sets_later():
    midsummer_far_north = fixed_sun("02:30", "23:45")
    evening = window("sunset", "23:30")
    for clock in ("00:10:00", "12:00:00", "23:29:00", "23:50:00"):
        assert in_window(evening, at(THU, clock), midsummer_far_north) is False


def test_a_sun_window_without_a_sun_function_is_unknown():
    assert in_window(window("sunset", "sunrise"), at(THU, "23:00:00"), None) is None
    assert in_window(window("22:00", "06:00"), at(THU, "23:00:00"), None) is True  # needs no sun


@pytest.mark.parametrize("clock", ["00:00:00", "09:00:00", "15:00:00", "23:59:59"])
def test_polar_night_is_night_all_day_and_never_day(clock):
    night = polar(Polar.NIGHT)
    assert in_window(window("sunset", "sunrise"), at(THU, clock), night) is True
    assert in_window(window("sunrise", "sunset"), at(THU, clock), night) is False


@pytest.mark.parametrize("clock", ["00:00:00", "09:00:00", "15:00:00", "23:59:59"])
def test_midnight_sun_is_day_all_day_and_never_night(clock):
    day = polar(Polar.DAY)
    assert in_window(window("sunrise", "sunset"), at(THU, clock), day) is True
    assert in_window(window("sunset", "sunrise"), at(THU, clock), day) is False


def test_the_first_sunrise_after_the_polar_night_ends_the_night_window():
    def sun(day: date) -> SunDay:
        if day < date(2026, 12, 11):
            return SunDay(None, None, Polar.NIGHT)
        return SunDay(midnight(day) + 11 * 60, midnight(day) + 12 * 60)  # up for an hour

    night = window("sunset", "sunrise")
    assert in_window(night, at(THU, "12:00:00"), sun) is True
    assert in_window(night, at(FRI, "10:59:00"), sun) is True
    assert in_window(night, at(FRI, "11:30:00"), sun) is False
    assert in_window(night, at(FRI, "12:00:00"), sun) is True


# --- reading and refusing ----------------------------------------------------------------


def test_an_unquoted_time_in_yaml_is_read_as_minutes():
    # PyYAML reads 22:00 as the base-60 integer 1320 but leaves 06:00 as text.
    loaded = yaml.safe_load("{from: 22:00, to: 06:00}")
    assert loaded == {"from": 1320, "to": "06:00"}
    read = TimeWindow.from_dict(loaded)
    assert (read.start, read.end) == ("22:00", "06:00")
    assert TimeWindow.from_dict({"from": 570, "to": "9:45"}).to_dict() == {
        "from": "09:30",
        "to": "09:45",
    }


def test_times_are_written_so_that_yaml_reads_them_back_as_text():
    written = yaml.dump(window("22:00", "06:00", days=["fri"]).to_dict())
    assert "'22:00'" in written  # quoted
    assert TimeWindow.from_dict(yaml.safe_load(written)) == window("22:00", "06:00", days=["fri"])


def test_a_window_round_trips_with_only_what_was_set():
    assert window("sunset", "sunrise").to_dict() == {"from": "sunset", "to": "sunrise"}
    full = {"from": "sunset", "to": "23:30", "from_offset_min": -20, "days": ["mon", "tue"]}
    assert TimeWindow.from_dict(full).to_dict() == full
    assert window("Sunset", "SUNRISE").to_dict() == {"from": "sunset", "to": "sunrise"}


REFUSED = [
    ({"from": "22:00", "to": "22:00"}, "the same"),
    ({"from": "sunset", "to": "18:00"}, "the same"),  # as written: sunset counts as 18:00
    ({"from": "sunrise", "to": "sunset", "to_offset_min": -720}, "the same"),
    ({"from": "25:00", "to": "06:00"}, "not a time"),
    ({"from": "22:00", "to": "dusk"}, "not a time"),
    ({"from": "22:60", "to": "06:00"}, "not a time"),
    ({"from": 5000, "to": "06:00"}, "not a time"),  # an integer that is not minutes of a day
    ({"from": "22:00", "to": "06:00", "from_offset_min": 10}, "applies to sunrise or sunset"),
    ({"from": "sunset", "to": "sunrise", "from_offset_min": 721}, "between"),
    ({"from": "sunset", "to": "sunrise", "to_offset_min": "soon"}, None),  # not a number at all
    ({"from": "22:00", "to": "06:00", "days": ["fri", "someday"]}, "not a day"),
    ({"from": "22:00", "to": "06:00", "days": "fri"}, "list"),
]


@pytest.mark.parametrize("data, words", REFUSED)
def test_validate_refuses(data, words):
    with pytest.raises(ValueError, match=words):
        TimeWindow.from_dict(data).validate()


def test_validate_accepts_what_the_plan_shows():
    for data in (
        {"from": "sunset", "to": "sunrise"},
        {"from": "22:00", "to": "06:00", "days": ["mon", "tue", "wed", "thu", "fri"]},
        {"from": "sunset", "from_offset_min": -20, "to": "23:30"},
        {"from": "sunset", "to": "sunset", "to_offset_min": 300},
    ):
        TimeWindow.from_dict(data).validate()


def test_a_window_with_an_unreadable_bound_is_unknown_not_an_error():
    assert in_window(window("dusk", "06:00"), at(THU, "23:00:00")) is None


# --- wall minutes and sun moments ------------------------------------------------------


def test_wall_minutes():
    noon = wall_minute(at(THU, "12:00:30"))
    assert noon == midnight(date(2026, 12, 10)) + 12 * 60 + 0.5
    assert wall_date(noon) == date(2026, 12, 10)
    assert wall_date(midnight(date(2026, 12, 11))) == date(2026, 12, 11)
    assert wall_date(midnight(date(2026, 12, 11)) - 1) == date(2026, 12, 10)
    assert format_wall(noon) == "12:00"


def test_a_sun_moment_is_the_minute_nearest_the_shifted_event():
    sun = fixed_sun("08:10", "16:20")
    day = date(2026, 12, 10)
    assert sun_moment("sunrise", 15, day, sun) == midnight(day) + 8 * 60 + 25
    assert sun_moment("sunset", -30, day, sun) == midnight(day) + 15 * 60 + 50
    assert sun_moment("sunset", 0, day, polar(Polar.NIGHT)) is None

    def five_seconds_before_1638(day: date) -> SunDay:
        return SunDay(midnight(day) + 7 * 60, midnight(day) + 16 * 60 + 38 - 5 / 60)

    # A table prints that sunset as 16:38, and that is the minute it fires in.
    assert sun_moment("sunset", 0, day, five_seconds_before_1638) == midnight(day) + 16 * 60 + 38


def test_matching_a_minute_against_a_sun_moment():
    sun = fixed_sun("08:10", "16:20")
    thursday, friday = date(2026, 12, 10), date(2026, 12, 11)
    sunset = midnight(thursday) + 16 * 60 + 20
    assert sun_moment_is("sunset", 0, None, sunset, sun)
    assert not sun_moment_is("sunset", 0, None, sunset + 1, sun)
    assert sun_moment_is("sunset", 0, ["thu"], sunset, sun)
    assert not sun_moment_is("sunset", 0, ["fri"], sunset, sun)
    # Nine hours after Thursday's sunset is 01:20 on Friday, and is still
    # Thursday's moment.
    late = midnight(friday) + 80
    assert sun_moment_is("sunset", 540, None, late, sun)
    assert sun_moment_is("sunset", 540, ["thu"], late, sun)
    assert not sun_moment_is("sunset", 540, ["fri"], late, sun)
