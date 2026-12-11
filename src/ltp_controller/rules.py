"""Data structures for input event rules."""

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any
from uuid import uuid4


class TriggerType(str, Enum):
    """Type of trigger for a rule."""

    INPUT_CHANGE = "input_change"  # Edge: fires when the value changes
    INPUT_STATE = "input_state"  # Level: on while the condition holds
    SCHEDULE = "schedule"  # A moment: cron expression, or sunrise/sunset
    TIME_WINDOW = "time_window"  # Level: on while the time is inside a window


class ActionType(str, Enum):
    """Type of action to execute."""

    SET_CONTROL = "set_control"
    ENABLE_ROUTE = "enable_route"
    DISABLE_ROUTE = "disable_route"
    ENABLE_SOURCE = "enable_source"
    DISABLE_SOURCE = "disable_source"
    SET_PIXEL = "set_pixel"
    FILL_SOLID = "fill_solid"
    CLEAR = "clear"
    START_SEQUENCE = "start_sequence"
    STOP_SEQUENCE = "stop_sequence"


class ComparisonOp(str, Enum):
    """Comparison operator for trigger conditions."""

    EQUALS = "eq"
    NOT_EQUALS = "ne"
    CHANGED_TO = "changed_to"
    CHANGED_FROM = "changed_from"
    GREATER_THAN = "gt"
    AT_LEAST = "ge"
    LESS_THAN = "lt"
    AT_MOST = "le"


# The comparisons that need a number on both sides.
ORDERING_OPS = frozenset(
    {
        ComparisonOp.GREATER_THAN,
        ComparisonOp.AT_LEAST,
        ComparisonOp.LESS_THAN,
        ComparisonOp.AT_MOST,
    }
)
# Of those, the ones that are true above the value; the rest are true below.
RISING_OPS = frozenset({ComparisonOp.GREATER_THAN, ComparisonOp.AT_LEAST})

INPUT_TRIGGERS = frozenset({TriggerType.INPUT_CHANGE, TriggerType.INPUT_STATE})
# Triggers that are on or off, as opposed to firing at a moment.
LEVEL_TRIGGERS = frozenset({TriggerType.INPUT_STATE, TriggerType.TIME_WINDOW})

# Day names as rules write them; index = time.struct_time.tm_wday.
DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

SUNRISE = "sunrise"
SUNSET = "sunset"
SUN_EVENTS = (SUNRISE, SUNSET)

MINUTES_PER_DAY = 24 * 60
# Where sunrise and sunset count as falling when a window's bounds are
# compared as written (does it run past midnight? are they equal?).
NOMINAL_SUN_MIN = {SUNRISE: 6 * 60, SUNSET: 18 * 60}
# Furthest a moment or a window bound may be moved from sunrise or sunset.
# Half a day: beyond that it is nearer the next sunrise or sunset.
MAX_SUN_OFFSET_MIN = 12 * 60


def is_number(value: Any) -> bool:
    """A finite int or float. A boolean is not a number here: an input that
    reads true is not "greater than 0"."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def day_key(name: Any) -> str:
    """A day name as the rule engine compares it: "Thursday" -> "thu"."""
    return str(name).lower()[:3]


def parse_clock(text: Any) -> int | None:
    """Minutes since midnight for "HH:MM" (or "H:MM"); None if it is not one."""
    if not isinstance(text, str):
        return None
    hours, sep, minutes = text.strip().partition(":")
    if not sep or not hours.isdigit() or not minutes.isdigit() or len(minutes) != 2:
        return None
    h, m = int(hours), int(minutes)
    if h > 23 or m > 59:
        return None
    return h * 60 + m


def format_clock(minutes: int) -> str:
    """ "HH:MM" for minutes since midnight."""
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _read_bound(raw: Any) -> str:
    """A window bound as kept in memory: "HH:MM", "sunrise" or "sunset".

    PyYAML reads an unquoted 22:00 as the integer 1320 (base 60), so an
    integer is taken as minutes since midnight. Anything else is kept as
    text for validate() to refuse, not raised here: a rule that fails to
    load is dropped, and then disappears from the file at the next save.
    """
    if isinstance(raw, int) and not isinstance(raw, bool) and 0 <= raw < MINUTES_PER_DAY:
        return format_clock(raw)
    text = str(raw).strip()
    if text.lower() in SUN_EVENTS:
        return text.lower()
    minutes = parse_clock(text)
    return format_clock(minutes) if minutes is not None else text


def _read_number(data: dict[str, Any], key: str, default: Any) -> Any:
    """A numeric field: kept as the int or float it was written as, so a rule
    saved again reads the same; text that is a number becomes a float."""
    raw = data.get(key, default)
    if isinstance(raw, str):
        return float(raw)
    return raw


def _check_seconds(name: str, value: Any) -> None:
    if not is_number(value) or value < 0:
        raise ValueError(f"{name} must be a number of seconds, 0 or more")


def _check_offset(name: str, value: Any) -> None:
    if not is_number(value) or abs(value) > MAX_SUN_OFFSET_MIN:
        raise ValueError(
            f"{name} must be a number of minutes between "
            f"-{MAX_SUN_OFFSET_MIN} and {MAX_SUN_OFFSET_MIN}"
        )


def _check_days(days: Any) -> None:
    if not days:
        return
    if not isinstance(days, list):
        # ValueError, not TypeError: the web API turns a ValueError into a 400.
        raise ValueError("days must be a list of day names")  # noqa: TRY004
    for day in days:
        if day_key(day) not in DAY_NAMES:
            raise ValueError(f"'{day}' is not a day; use {', '.join(DAY_NAMES)}")


@dataclass
class TimeWindow:
    """A span of the day a rule is limited to: 22:00 to 06:00, sunset to
    sunrise. Used as Rule.during and as the condition of a TIME_WINDOW
    trigger. Evaluated by time_window.in_window.

    In a dict the bounds are "from" and "to" ("from" is a Python keyword,
    hence start and end here).
    """

    start: str  # "HH:MM" local time, "sunrise" or "sunset"
    end: str
    start_offset_min: float = 0  # minutes added to a sunrise/sunset bound
    end_offset_min: float = 0
    days: list[str] | None = None  # the days a window may start on

    def uses_sun(self) -> bool:
        """True if a bound is sunrise or sunset, so a location is needed."""
        return self.start in SUN_EVENTS or self.end in SUN_EVENTS

    def nominal_minutes(self) -> tuple[float, float]:
        """The bounds as written, in minutes since midnight, with sunrise
        counted as 06:00 and sunset as 18:00 plus their offsets. Raises
        ValueError for a bound that is neither a time nor a sun event."""
        return (
            self._nominal(self.start, self.start_offset_min, "from"),
            self._nominal(self.end, self.end_offset_min, "to"),
        )

    @staticmethod
    def _nominal(bound: str, offset_min: float, key: str) -> float:
        if bound in SUN_EVENTS:
            return NOMINAL_SUN_MIN[bound] + offset_min
        minutes = parse_clock(bound)
        if minutes is None:
            raise ValueError(f"'{key}: {bound}' is not a time (HH:MM), sunrise or sunset")
        return minutes

    def runs_past_midnight(self) -> bool:
        """True if "to" belongs to the day after "from": 22:00 to 06:00,
        sunset to sunrise. Decided from the bounds as written, once, so the
        answer does not flip with the season."""
        start, end = self.nominal_minutes()
        return start > end

    def validate(self) -> None:
        """Raise ValueError for a window that cannot be evaluated."""
        start, end = self.nominal_minutes()
        for bound, offset, key in (
            (self.start, self.start_offset_min, "from_offset_min"),
            (self.end, self.end_offset_min, "to_offset_min"),
        ):
            _check_offset(key, offset)
            if offset and bound not in SUN_EVENTS:
                raise ValueError(f"{key} applies to sunrise or sunset, not to a clock time")
        if start == end:
            raise ValueError("a time window's 'from' and 'to' are the same")
        _check_days(self.days)

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary. Clock times are text ("22:00"), which
        yaml.dump writes quoted."""
        result: dict[str, Any] = {"from": self.start, "to": self.end}
        if self.start_offset_min:
            result["from_offset_min"] = self.start_offset_min
        if self.end_offset_min:
            result["to_offset_min"] = self.end_offset_min
        if self.days:
            result["days"] = self.days
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TimeWindow":
        """Create from dictionary."""
        return cls(
            start=_read_bound(data["from"]),
            end=_read_bound(data["to"]),
            start_offset_min=_read_number(data, "from_offset_min", 0),
            end_offset_min=_read_number(data, "to_offset_min", 0),
            days=data.get("days"),
        )


@dataclass
class Trigger:
    """Defines when a rule should fire.

    For INPUT_CHANGE/INPUT_STATE: uses sink_id, input_id, comparison, value;
        INPUT_CHANGE also cooldown_s; INPUT_STATE also release, for_s,
        hold_s, stale_s.
    For SCHEDULE: uses cron or at (+ offset_min), jitter_minutes, days.
    For TIME_WINDOW: uses window.
    """

    type: TriggerType
    # Input trigger fields
    sink_id: str = ""
    input_id: int = 0
    comparison: ComparisonOp = ComparisonOp.CHANGED_TO
    value: Any = True
    # Schedule trigger fields
    cron: str = ""  # cron expression: "min hour dom mon dow"
    jitter_minutes: float = 0  # random 0..N minutes added to fire time
    days: list[str] | None = None  # optional day filter: ["mon","tue",...]
    at: str | None = None  # "sunrise" or "sunset", in place of cron
    offset_min: float = 0  # minutes added to `at`; may be negative
    # Edge (INPUT_CHANGE) timing
    cooldown_s: float = 0  # after firing, ignore matches for this long
    # Level (INPUT_STATE) conditioning and timing
    release: float | None = None  # second threshold: where a gt/lt lets go
    for_s: float = 0  # the condition must hold this long to turn on
    hold_s: float = 0  # stays on this long after the condition ends
    stale_s: float | None = None  # device unreachable this long = false
    # TIME_WINDOW: the window that is the condition
    window: TimeWindow | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary. A field added after the first version is
        written only when it is set, so older rules save as they always did."""
        result: dict[str, Any]
        if self.type == TriggerType.SCHEDULE:
            result = {"type": self.type.value}
            if self.at is None or self.cron:
                result["cron"] = self.cron
            if self.at is not None:
                result["at"] = self.at
            if self.offset_min:
                result["offset_min"] = self.offset_min
            if self.jitter_minutes > 0:
                result["jitter_minutes"] = self.jitter_minutes
            if self.days:
                result["days"] = self.days
            return result
        if self.type == TriggerType.TIME_WINDOW:
            result = {"type": self.type.value}
            if self.window is not None:
                result.update(self.window.to_dict())
            return result
        result = {
            "type": self.type.value,
            "sink_id": self.sink_id,
            "input_id": self.input_id,
            "comparison": self.comparison.value,
            "value": self.value,
        }
        # Written whenever set, even on a trigger type they do not apply to:
        # validate() refuses that, and a save must not quietly repair it.
        if self.release is not None:
            result["release"] = self.release
        if self.for_s:
            result["for_s"] = self.for_s
        if self.hold_s:
            result["hold_s"] = self.hold_s
        if self.cooldown_s:
            result["cooldown_s"] = self.cooldown_s
        if self.stale_s is not None:
            result["stale_s"] = self.stale_s
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Trigger":
        """Create from dictionary."""
        trigger_type = TriggerType(data["type"])
        if trigger_type == TriggerType.SCHEDULE:
            return cls(
                type=trigger_type,
                cron=data.get("cron", ""),
                jitter_minutes=float(data.get("jitter_minutes", 0)),
                days=data.get("days"),
                at=data.get("at"),
                offset_min=_read_number(data, "offset_min", 0),
            )
        if trigger_type == TriggerType.TIME_WINDOW:
            return cls(type=trigger_type, window=TimeWindow.from_dict(data))
        return cls(
            type=trigger_type,
            sink_id=data["sink_id"],
            input_id=data["input_id"],
            comparison=ComparisonOp(data.get("comparison", "changed_to")),
            value=data.get("value", True),
            cooldown_s=_read_number(data, "cooldown_s", 0),
            release=_read_number(data, "release", None),
            for_s=_read_number(data, "for_s", 0),
            hold_s=_read_number(data, "hold_s", 0),
            stale_s=_read_number(data, "stale_s", None),
        )

    def validate(self) -> None:
        """Raise ValueError for a trigger that cannot mean what it says.

        Only what was added after the first four comparisons is checked, so
        every trigger that loaded before this existed still passes.
        """
        level_input = self.type == TriggerType.INPUT_STATE
        _check_seconds("for_s", self.for_s)
        _check_seconds("hold_s", self.hold_s)
        _check_seconds("cooldown_s", self.cooldown_s)
        if self.stale_s is not None:
            _check_seconds("stale_s", self.stale_s)
        if not level_input:
            for name, is_set in (
                ("release", self.release is not None),
                ("for_s", bool(self.for_s)),
                ("hold_s", bool(self.hold_s)),
                ("stale_s", self.stale_s is not None),
            ):
                if is_set:
                    raise ValueError(f"{name} applies to an input_state trigger only")
        if self.cooldown_s and self.type != TriggerType.INPUT_CHANGE:
            raise ValueError("cooldown_s applies to an input_change trigger only")

        if self.type in INPUT_TRIGGERS:
            ordering = self.comparison in ORDERING_OPS
            if ordering and not is_number(self.value):
                raise ValueError(
                    f"comparison '{self.comparison.value}' needs a number as its value"
                )
            if self.release is not None:
                if not ordering:
                    raise ValueError("release needs a gt, ge, lt or le comparison")
                if not is_number(self.release):
                    raise ValueError("release must be a number")
                rising = self.comparison in RISING_OPS
                if (rising and self.release > self.value) or (
                    not rising and self.release < self.value
                ):
                    side = "at or below" if rising else "at or above"
                    raise ValueError(
                        f"release must be {side} the value for '{self.comparison.value}'"
                    )
        elif self.type == TriggerType.SCHEDULE:
            if self.at is not None:
                if self.at not in SUN_EVENTS:
                    raise ValueError(f"at must be sunrise or sunset, not '{self.at}'")
                if self.cron:
                    raise ValueError("a schedule has a cron or 'at', not both")
            _check_offset("offset_min", self.offset_min)
            if self.offset_min and self.at is None:
                raise ValueError("offset_min applies to 'at: sunrise' or 'at: sunset' only")
        elif self.type == TriggerType.TIME_WINDOW:
            if self.window is None:
                raise ValueError("a time_window trigger needs 'from' and 'to'")
            self.window.validate()


@dataclass
class Action:
    """Defines what happens when a rule fires."""

    type: ActionType
    target_id: str  # sink_id, route_id, or source_id
    control_id: str | None = None  # for SET_CONTROL
    value: Any = None

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary."""
        result: dict[str, Any] = {
            "type": self.type.value,
            "target_id": self.target_id,
        }
        if self.control_id is not None:
            result["control_id"] = self.control_id
        if self.value is not None:
            result["value"] = self.value
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Action":
        """Create from dictionary."""
        return cls(
            type=ActionType(data["type"]),
            target_id=data["target_id"],
            control_id=data.get("control_id"),
            value=data.get("value"),
        )


@dataclass
class Rule:
    """A complete rule with trigger and actions.

    An edge or schedule rule runs `actions` each time it fires. A level rule
    (INPUT_STATE, TIME_WINDOW) runs `actions` when it turns on and
    `exit_actions` when it turns off. `during` limits an input rule to a
    time window: outside it the rule's condition counts as false.
    """

    id: str
    name: str
    enabled: bool
    trigger: Trigger
    actions: list[Action]
    last_triggered: float | None = None
    trigger_count: int = 0
    exit_actions: list[Action] = field(default_factory=list)
    during: TimeWindow | None = None

    @property
    def is_level(self) -> bool:
        """True for a rule that is on or off (see LEVEL_TRIGGERS)."""
        return self.trigger.type in LEVEL_TRIGGERS

    def windows(self) -> list[TimeWindow]:
        """The time windows this rule depends on: none, or one."""
        found = [self.during, self.trigger.window]
        return [w for w in found if w is not None]

    def needs_sun(self) -> bool:
        """True if the rule cannot work without the controller's location."""
        return self.trigger.at is not None or any(w.uses_sun() for w in self.windows())

    def validate(self) -> None:
        """Raise ValueError for a rule that cannot mean what it says."""
        self.trigger.validate()
        if self.during is not None:
            if self.trigger.type not in INPUT_TRIGGERS:
                raise ValueError("'during' applies to a rule with an input trigger only")
            self.during.validate()
        if self.exit_actions and not self.is_level:
            raise ValueError(
                "exit_actions apply to a rule with an input_state or time_window trigger only"
            )

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary."""
        result: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "enabled": self.enabled,
            "trigger": self.trigger.to_dict(),
            "actions": [a.to_dict() for a in self.actions],
        }
        if self.exit_actions:
            result["exit_actions"] = [a.to_dict() for a in self.exit_actions]
        if self.during is not None:
            result["during"] = self.during.to_dict()
        result["last_triggered"] = self.last_triggered
        result["trigger_count"] = self.trigger_count
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Rule":
        """Create from dictionary."""
        during = data.get("during")
        return cls(
            id=data.get("id", str(uuid4())),
            name=data["name"],
            enabled=data.get("enabled", True),
            trigger=Trigger.from_dict(data["trigger"]),
            actions=[Action.from_dict(a) for a in data.get("actions", [])],
            last_triggered=data.get("last_triggered"),
            trigger_count=data.get("trigger_count", 0),
            exit_actions=[Action.from_dict(a) for a in data.get("exit_actions") or []],
            during=TimeWindow.from_dict(during) if during else None,
        )

    @classmethod
    def create(
        cls,
        name: str,
        trigger: Trigger,
        actions: list[Action],
        enabled: bool = True,
        exit_actions: list[Action] | None = None,
        during: TimeWindow | None = None,
    ) -> "Rule":
        """Create a new rule with auto-generated ID."""
        return cls(
            id=str(uuid4()),
            name=name,
            enabled=enabled,
            trigger=trigger,
            actions=actions,
            exit_actions=list(exit_actions or []),
            during=during,
        )


@dataclass
class InputState:
    """Current state of an input on a sink."""

    input_id: int
    name: str
    input_type: str  # button, switch, encoder, analog, motion, etc.
    value: Any
    timestamp: int | None = None  # Device timestamp in milliseconds

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary."""
        return {
            "input_id": self.input_id,
            "name": self.name,
            "type": self.input_type,
            "value": self.value,
            "timestamp": self.timestamp,
        }
