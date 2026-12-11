"""Sunrise and sunset against published tables.

Reference values: US Naval Observatory, Astronomical Applications
Department, "Complete Sun and Moon Data for One Day" API (version 4.0.1),
https://aa.usno.navy.mil/api/rstt/oneday?date=YYYY-MM-DD&coords=LAT,LON&tz=0
read on 2026-12-10. Times are UTC, as published, to the minute. USNO
defines sunrise and sunset as the moments "the geometric zenith distance of
center of the Sun is 90.8333 degrees" (https://aa.usno.navy.mil/faq/RST_defs),
the definition sun.py uses.
"""

from datetime import date, timedelta

import pytest

from ltp_controller.sun import Polar, sun_times

# The table is rounded to the minute and the function is good to about one.
TOLERANCE_MIN = 2.0


def minutes(clock: str) -> int:
    hours, mins = clock.split(":")
    return int(hours) * 60 + int(mins)


# date, latitude, longitude, sunrise, sunset: both solstices and an equinox
# at four latitudes on or near the Greenwich meridian's side of the world.
USNO = [
    ("2026-03-20", 0.0, 0.0, "06:04", "18:11"),
    ("2026-06-21", 0.0, 0.0, "05:58", "18:05"),
    ("2026-12-21", 0.0, 0.0, "05:54", "18:02"),
    ("2026-03-20", 40.0, 0.0, "06:04", "18:12"),
    ("2026-06-21", 40.0, 0.0, "04:31", "19:32"),
    ("2026-12-21", 40.0, 0.0, "07:18", "16:38"),
    ("2026-03-20", 60.0, 25.0, "04:22", "16:34"),
    ("2026-06-21", 60.0, 25.0, "00:56", "19:48"),
    ("2026-12-21", 60.0, 25.0, "07:22", "13:14"),
    ("2026-03-20", 70.0, 20.0, "04:40", "16:58"),
]


@pytest.mark.parametrize("day, latitude, longitude, sunrise, sunset", USNO)
def test_against_the_usno_table(day, latitude, longitude, sunrise, sunset):
    times = sun_times(date.fromisoformat(day), latitude, longitude)
    assert times.polar is None
    assert times.sunrise == pytest.approx(minutes(sunrise), abs=TOLERANCE_MIN)
    assert times.sunset == pytest.approx(minutes(sunset), abs=TOLERANCE_MIN)


# 35 S, 150 E, ten hours ahead of Greenwich. For a UTC date USNO lists the
# sunset of that local date and then the sunrise of the next one: date,
# that sunrise, that sunset.
USNO_SOUTH_EAST = [
    ("2026-03-20", "20:04", "08:12"),
    ("2026-06-21", "21:08", "06:56"),
    ("2026-12-21", "18:43", "09:13"),
]


@pytest.mark.parametrize("day, next_sunrise, sunset", USNO_SOUTH_EAST)
def test_far_east_of_greenwich_the_sunrise_falls_on_the_previous_utc_date(
    day, next_sunrise, sunset
):
    today = date.fromisoformat(day)
    assert sun_times(today, -35.0, 150.0).sunset == pytest.approx(
        minutes(sunset), abs=TOLERANCE_MIN
    )
    tomorrow = sun_times(today + timedelta(days=1), -35.0, 150.0)
    assert tomorrow.sunrise < 0  # minutes after 00:00 UTC of its own date
    assert tomorrow.sunrise + 24 * 60 == pytest.approx(minutes(next_sunrise), abs=TOLERANCE_MIN)


def test_no_sunset_under_the_midnight_sun():
    # USNO for 2026-06-21 at 70 N, 20 E: "Object continuously above the Horizon".
    times = sun_times(date(2026, 6, 21), 70.0, 20.0)
    assert (times.sunrise, times.sunset, times.polar) == (None, None, Polar.DAY)


def test_no_sunrise_in_the_polar_night():
    # USNO for 2026-12-21 at 70 N, 20 E: "Object continuously below the Horizon".
    times = sun_times(date(2026, 12, 21), 70.0, 20.0)
    assert (times.sunrise, times.sunset, times.polar) == (None, None, Polar.NIGHT)


def test_the_seasons_are_the_other_way_round_in_the_south():
    assert sun_times(date(2026, 6, 21), -70.0, 20.0).polar is Polar.NIGHT
    assert sun_times(date(2026, 12, 21), -70.0, 20.0).polar is Polar.DAY


def test_a_tenth_of_a_degree_of_longitude_moves_the_times_by_24_seconds():
    # Why one decimal place of the location is enough for 30 s resolution.
    here = sun_times(date(2026, 12, 10), 45.0, 0.0)
    there = sun_times(date(2026, 12, 10), 45.0, 0.1)
    assert here.sunrise - there.sunrise == pytest.approx(0.4, abs=0.01)
    assert here.sunset - there.sunset == pytest.approx(0.4, abs=0.01)


def test_every_day_of_a_year_at_mid_latitudes_has_a_sunrise_before_its_sunset():
    day = date(2026, 1, 1)
    while day.year == 2026:
        for latitude in (-50.0, 0.0, 50.0):
            times = sun_times(day, latitude, 0.0)
            assert times.polar is None
            assert 0 < times.sunrise < times.sunset < 24 * 60
        day += timedelta(days=1)
