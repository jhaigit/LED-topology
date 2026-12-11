"""Sunrise and sunset for a date and a place, computed here.

Pure arithmetic: no network, no time zone, no dependency. The formulas are
the ones behind NOAA's solar calculator (from Meeus, "Astronomical
Algorithms"), good to about a minute away from the poles. Sunrise and
sunset are the moments the centre of the sun is 90.833 degrees from the
zenith: 34' of refraction at the horizon plus the sun's 16' radius, the
definition the US Naval Observatory tables use.
"""

import math
from dataclasses import dataclass
from datetime import date
from enum import Enum

# Zenith distance of the sun's centre at sunrise and sunset, degrees.
SUNRISE_ZENITH_DEG = 90.833

MINUTES_PER_DAY = 24 * 60
# The sun crosses one degree of longitude in four minutes.
MINUTES_PER_DEGREE = 4.0
# Julian date of 2000-01-01 12:00 TT, the epoch the series below count from.
J2000 = 2451545.0
DAYS_PER_JULIAN_CENTURY = 36525.0
# Julian date at 00:00 UTC = date.toordinal() + this.
JULIAN_DATE_OF_ORDINAL_ZERO = 1721424.5


class Polar(str, Enum):
    """A date on which the sun neither rises nor sets."""

    DAY = "day"  # above the horizon all day (midnight sun)
    NIGHT = "night"  # below the horizon all day


@dataclass(frozen=True)
class SunTimes:
    """Sunrise and sunset of one solar day, in minutes after 00:00 UTC on
    the date asked for. East of Greenwich the sunrise can be negative (it
    falls on the previous UTC date) and in the west the sunset can exceed
    1440. Both are None when `polar` is set."""

    sunrise: float | None
    sunset: float | None
    polar: Polar | None = None


def _declination_and_equation_of_time(julian_date: float) -> tuple[float, float]:
    """The sun's declination (radians) and the equation of time (minutes)."""
    t = (julian_date - J2000) / DAYS_PER_JULIAN_CENTURY
    mean_longitude = math.radians((280.46646 + t * (36000.76983 + t * 0.0003032)) % 360.0)
    mean_anomaly = math.radians(357.52911 + t * (35999.05029 - 0.0001537 * t))
    eccentricity = 0.016708634 - t * (0.000042037 + 0.0000001267 * t)
    centre = (
        math.sin(mean_anomaly) * (1.914602 - t * (0.004817 + 0.000014 * t))
        + math.sin(2 * mean_anomaly) * (0.019993 - 0.000101 * t)
        + math.sin(3 * mean_anomaly) * 0.000289
    )
    true_longitude = math.degrees(mean_longitude) + centre
    node = math.radians(125.04 - 1934.136 * t)
    apparent_longitude = math.radians(true_longitude - 0.00569 - 0.00478 * math.sin(node))
    mean_obliquity = (
        23.0 + (26.0 + (21.448 - t * (46.815 + t * (0.00059 - t * 0.001813))) / 60.0) / 60.0
    )
    obliquity = math.radians(mean_obliquity + 0.00256 * math.cos(node))
    declination = math.asin(math.sin(obliquity) * math.sin(apparent_longitude))

    y = math.tan(obliquity / 2.0) ** 2
    equation_of_time = MINUTES_PER_DEGREE * math.degrees(
        y * math.sin(2 * mean_longitude)
        - 2 * eccentricity * math.sin(mean_anomaly)
        + 4 * eccentricity * y * math.sin(mean_anomaly) * math.cos(2 * mean_longitude)
        - 0.5 * y * y * math.sin(4 * mean_longitude)
        - 1.25 * eccentricity * eccentricity * math.sin(2 * mean_anomaly)
    )
    return declination, equation_of_time


def _cos_hour_angle(latitude_rad: float, declination: float) -> float:
    """Cosine of the sun's hour angle at sunrise/sunset. Above 1: the sun
    does not rise that day; below -1: it does not set."""
    return math.cos(math.radians(SUNRISE_ZENITH_DEG)) / (
        math.cos(latitude_rad) * math.cos(declination)
    ) - math.tan(latitude_rad) * math.tan(declination)


def sun_times(day: date, latitude: float, longitude: float) -> SunTimes:
    """Sunrise and sunset of the solar day whose noon falls on `day` at this
    longitude: for a host whose time zone fits its longitude, the local date.

    latitude: degrees, north positive. longitude: degrees, east positive.
    """
    midnight_utc = day.toordinal() + JULIAN_DATE_OF_ORDINAL_ZERO
    latitude_rad = math.radians(latitude)

    def at(minutes_utc: float) -> tuple[float, float]:
        """(cos of the hour angle, solar noon in minutes UTC) from the sun's
        position at that time of the day."""
        declination, equation_of_time = _declination_and_equation_of_time(
            midnight_utc + minutes_utc / MINUTES_PER_DAY
        )
        noon = MINUTES_PER_DAY / 2 - MINUTES_PER_DEGREE * longitude - equation_of_time
        return _cos_hour_angle(latitude_rad, declination), noon

    # First pass: the sun as it stands at local mean noon.
    mean_noon = MINUTES_PER_DAY / 2 - MINUTES_PER_DEGREE * longitude
    cos_h, noon = at(mean_noon)
    if cos_h > 1.0:
        return SunTimes(None, None, Polar.NIGHT)
    if cos_h < -1.0:
        return SunTimes(None, None, Polar.DAY)

    def refined(sign: int) -> float:
        """Second pass: the sun as it stands at the first estimate of the
        event itself (its declination moves by up to 0.4 degrees a day)."""
        estimate = noon + sign * MINUTES_PER_DEGREE * math.degrees(math.acos(cos_h))
        cos_h2, noon2 = at(estimate)
        if not -1.0 <= cos_h2 <= 1.0:  # the very edge of a polar season
            return estimate
        return noon2 + sign * MINUTES_PER_DEGREE * math.degrees(math.acos(cos_h2))

    return SunTimes(sunrise=refined(-1), sunset=refined(+1))
