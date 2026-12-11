"""The logic of a rule's condition and of a level rule's on/off state.

Pure: no clock, no timers, no asyncio. The rule engine supplies the events
and carries out the effects, so everything here can be tested by calling it.
"""

from enum import Enum
from typing import Any

from ltp_controller.rules import ORDERING_OPS, RISING_OPS, ComparisonOp, Trigger, is_number


class Level(str, Enum):
    """Where a level rule is. `actions` run on reaching ON from OFF or
    WAITING_ON; `exit_actions` on reaching OFF from ON or WAITING_OFF."""

    OFF = "off"
    WAITING_ON = "waiting_on"  # condition true, for_s not yet over
    ON = "on"
    WAITING_OFF = "waiting_off"  # condition false, hold_s not yet over


class Event(Enum):
    """What can happen to a level rule."""

    CONDITION_TRUE = "condition_true"
    CONDITION_FALSE = "condition_false"
    TIMER_ENDED = "timer_ended"


class Effect(Enum):
    """What the engine must do after a step."""

    RUN_ACTIONS = "run_actions"
    RUN_EXIT_ACTIONS = "run_exit_actions"
    START_FOR_TIMER = "start_for_timer"  # for_s seconds, then TIMER_ENDED
    START_HOLD_TIMER = "start_hold_timer"  # hold_s seconds, then TIMER_ENDED
    CANCEL_TIMER = "cancel_timer"


def compare(comparison: ComparisonOp, expected: Any, value: Any) -> bool | None:
    """Does `value` satisfy the comparison? None means unknown: there is no
    value yet, or an ordering comparison met something that is not a number."""
    if value is None:
        return None
    if comparison in ORDERING_OPS:
        if not is_number(value) or not is_number(expected):
            return None
        if comparison == ComparisonOp.GREATER_THAN:
            return value > expected
        if comparison == ComparisonOp.AT_LEAST:
            return value >= expected
        if comparison == ComparisonOp.LESS_THAN:
            return value < expected
        return value <= expected
    if comparison in (ComparisonOp.EQUALS, ComparisonOp.CHANGED_TO):
        return value == expected
    return value != expected


def condition(trigger: Trigger, value: Any, latched: bool | None) -> bool | None:
    """A level trigger's condition for the input's current value.

    `latched` is what this function returned last time for the same rule
    (None if there was no last time). It matters only with `release`: once
    true, the condition stays true until the value passes `release` on its
    way back. With no last time, a value inside the band counts as false.
    """
    passes = compare(trigger.comparison, trigger.value, value)
    if passes is None or passes or trigger.release is None:
        return passes
    if trigger.comparison not in ORDERING_OPS or not is_number(trigger.release):
        return passes
    if not latched:
        return False
    if trigger.comparison in RISING_OPS:
        return value >= trigger.release
    return value <= trigger.release


def edge_matches(trigger: Trigger, old_value: Any, new_value: Any) -> bool:
    """Does a change of the input from old_value to new_value fire an edge
    (input_change) trigger?"""
    comparison, expected = trigger.comparison, trigger.value
    if comparison == ComparisonOp.CHANGED_TO:
        return new_value == expected and old_value != expected
    if comparison == ComparisonOp.CHANGED_FROM:
        return old_value == expected and new_value != expected
    if comparison == ComparisonOp.EQUALS:
        return new_value == expected  # whatever the old value was
    if comparison == ComparisonOp.NOT_EQUALS:
        return new_value != expected
    # Ordering: a crossing. The new value passes and the old one did not; an
    # old value that is unknown counts as "did not", as changed_to treats it.
    return bool(compare(comparison, expected, new_value)) and not compare(
        comparison, expected, old_value
    )


def step(
    state: Level | None, event: Event, for_s: float, hold_s: float
) -> tuple[Level | None, tuple[Effect, ...]]:
    """One step of a level rule: the state after `event`, and what to do.

    `state` None is a rule with no state yet (just started, enabled or
    edited). Its first known condition decides: true is taken as "off,
    condition true", so for_s applies and the actions run; false as "on,
    condition false", so the full hold_s runs and then the exit actions.
    That is what brings things back in line after a controller restart
    without saved timers.
    """
    if state is None:
        if event is Event.TIMER_ENDED:
            return None, ()
        state = Level.OFF if event is Event.CONDITION_TRUE else Level.ON

    if state is Level.OFF:
        if event is Event.CONDITION_TRUE:
            if for_s > 0:
                return Level.WAITING_ON, (Effect.START_FOR_TIMER,)
            return Level.ON, (Effect.RUN_ACTIONS,)
    elif state is Level.WAITING_ON:
        if event is Event.CONDITION_FALSE:
            return Level.OFF, (Effect.CANCEL_TIMER,)
        if event is Event.TIMER_ENDED:
            return Level.ON, (Effect.RUN_ACTIONS,)
    elif state is Level.ON:
        if event is Event.CONDITION_FALSE:
            if hold_s > 0:
                return Level.WAITING_OFF, (Effect.START_HOLD_TIMER,)
            return Level.OFF, (Effect.RUN_EXIT_ACTIONS,)
    elif state is Level.WAITING_OFF:
        if event is Event.CONDITION_TRUE:
            return Level.ON, (Effect.CANCEL_TIMER,)
        if event is Event.TIMER_ENDED:
            return Level.OFF, (Effect.RUN_EXIT_ACTIONS,)
    return state, ()
