"""The condition of a rule and the on/off state machine of a level rule.
Pure functions: no loop, no clock."""

import pytest

from ltp_controller.rule_state import Effect, Event, Level, compare, condition, edge_matches, step
from ltp_controller.rules import ComparisonOp, Trigger, TriggerType

TRUE, FALSE, TIMER = Event.CONDITION_TRUE, Event.CONDITION_FALSE, Event.TIMER_ENDED
OFF, WAITING_ON, ON, WAITING_OFF = Level.OFF, Level.WAITING_ON, Level.ON, Level.WAITING_OFF

GT, GE, LT, LE = (
    ComparisonOp.GREATER_THAN,
    ComparisonOp.AT_LEAST,
    ComparisonOp.LESS_THAN,
    ComparisonOp.AT_MOST,
)


def level(comparison, value, release=None):
    return Trigger(TriggerType.INPUT_STATE, "dev", 0, comparison, value, release=release)


def edge(comparison, value):
    return Trigger(TriggerType.INPUT_CHANGE, "dev", 0, comparison, value)


# --- the state machine: every row of the table in the plan (§3.2) ---------------

FOR_S, HOLD_S = 2, 30

TABLE = [
    # state, event, for_s, hold_s, next state, effects
    (OFF, TRUE, 0, 0, ON, (Effect.RUN_ACTIONS,)),
    (OFF, TRUE, FOR_S, 0, WAITING_ON, (Effect.START_FOR_TIMER,)),
    (WAITING_ON, FALSE, FOR_S, 0, OFF, (Effect.CANCEL_TIMER,)),
    (WAITING_ON, TIMER, FOR_S, 0, ON, (Effect.RUN_ACTIONS,)),
    (ON, FALSE, 0, 0, OFF, (Effect.RUN_EXIT_ACTIONS,)),
    (ON, FALSE, 0, HOLD_S, WAITING_OFF, (Effect.START_HOLD_TIMER,)),
    (WAITING_OFF, TRUE, 0, HOLD_S, ON, (Effect.CANCEL_TIMER,)),
    (WAITING_OFF, TIMER, 0, HOLD_S, OFF, (Effect.RUN_EXIT_ACTIONS,)),
]


@pytest.mark.parametrize("state, event, for_s, hold_s, next_state, effects", TABLE)
def test_each_row_of_the_table(state, event, for_s, hold_s, next_state, effects):
    assert step(state, event, for_s, hold_s) == (next_state, effects)


NOTHING_HAPPENS = [
    (OFF, FALSE),  # still off
    (OFF, TIMER),  # a timer that was cancelled too late
    (WAITING_ON, TRUE),  # the for_s timer keeps running; it is not restarted
    (ON, TRUE),  # the condition coming back does not run the actions again
    (ON, TIMER),
    (WAITING_OFF, FALSE),  # the hold_s timer keeps running
]


@pytest.mark.parametrize("state, event", NOTHING_HAPPENS)
def test_the_other_combinations_change_nothing(state, event):
    assert step(state, event, FOR_S, HOLD_S) == (state, ())


def test_a_rule_with_no_state_and_a_true_condition_starts_as_off():
    assert step(None, TRUE, 0, 0) == (ON, (Effect.RUN_ACTIONS,))
    assert step(None, TRUE, FOR_S, HOLD_S) == (WAITING_ON, (Effect.START_FOR_TIMER,))


def test_a_rule_with_no_state_and_a_false_condition_starts_as_on():
    # The full hold runs, then the exit actions: a restart during a hold
    # leaves things on one hold_s longer at worst, never for good.
    assert step(None, FALSE, FOR_S, HOLD_S) == (WAITING_OFF, (Effect.START_HOLD_TIMER,))
    assert step(None, FALSE, 0, 0) == (OFF, (Effect.RUN_EXIT_ACTIONS,))


def test_a_rule_with_no_state_ignores_a_timer():
    assert step(None, TIMER, FOR_S, HOLD_S) == (None, ())


def test_a_blip_shorter_than_for_s_never_turns_the_rule_on():
    state, effects = step(OFF, TRUE, FOR_S, 0)
    state, more = step(state, FALSE, FOR_S, 0)
    assert (state, effects + more) == (OFF, (Effect.START_FOR_TIMER, Effect.CANCEL_TIMER))


def test_a_return_during_the_hold_runs_nothing():
    state, _ = step(ON, FALSE, 0, HOLD_S)
    assert step(state, TRUE, 0, HOLD_S) == (ON, (Effect.CANCEL_TIMER,))


# --- one comparison ---------------------------------------------------------------

COMPARISONS = [
    (ComparisonOp.EQUALS, True, True, True),
    (ComparisonOp.EQUALS, True, False, False),
    (ComparisonOp.CHANGED_TO, "near", "near", True),  # on a level trigger: equals
    (ComparisonOp.NOT_EQUALS, True, False, True),
    (ComparisonOp.CHANGED_FROM, True, True, False),  # on a level trigger: does not equal
    (GT, 30, 31, True),
    (GT, 30, 30, False),
    (GE, 30, 30, True),
    (GE, 30, 29.9, False),
    (LT, 20, 19, True),
    (LT, 20, 20, False),
    (LE, 20, 20, True),
    (LE, 20, 20.5, False),
]


@pytest.mark.parametrize("comparison, expected, value, result", COMPARISONS)
def test_compare(comparison, expected, value, result):
    assert compare(comparison, expected, value) is result


@pytest.mark.parametrize(
    "comparison, expected, value",
    [
        (ComparisonOp.EQUALS, True, None),  # no value yet
        (GT, 30, None),
        (GT, 30, "far"),  # not a number
        (LT, 1, True),  # a boolean is not a number: true is not "below 1"...
        (GE, 1, True),  # ...nor "at least 1"
        (GT, "30", 31),  # a rule written with text for its value
        (LT, 20, float("nan")),
    ],
)
def test_compare_does_not_know(comparison, expected, value):
    assert compare(comparison, expected, value) is None


# --- release: the band --------------------------------------------------------------


def test_release_below_a_rising_threshold():
    trigger = level(GT, 30, release=20)  # on above 30, off again only below 20
    latched = None
    seen = []
    for value in (10, 25, 31, 25, 20, 19.9, 25, 30, 30.1):
        latched = condition(trigger, value, latched)
        seen.append(latched)
    assert seen == [False, False, True, True, True, False, False, False, True]


def test_release_above_a_falling_threshold():
    trigger = level(LT, 20, release=30)  # on below 20, off again only above 30
    latched = None
    seen = []
    for value in (40, 25, 19, 25, 30, 30.1, 25, 20, 19.9):
        latched = condition(trigger, value, latched)
        seen.append(latched)
    assert seen == [False, False, True, True, True, False, False, False, True]


@pytest.mark.parametrize("comparison, value, release, inside", [(GE, 30, 20, 25), (LE, 20, 30, 25)])
def test_a_first_value_inside_the_band_counts_as_false(comparison, value, release, inside):
    assert condition(level(comparison, value, release), inside, None) is False


def test_without_release_the_condition_is_the_comparison():
    trigger = level(GT, 30)
    assert condition(trigger, 31, False) is True
    assert condition(trigger, 29, True) is False  # no band: what it was does not matter


def test_an_unknown_value_is_unknown_whatever_it_was_before():
    trigger = level(GT, 30, release=20)
    assert condition(trigger, None, True) is None
    assert condition(trigger, "far", True) is None


def test_release_is_ignored_on_an_equality_comparison():
    trigger = level(ComparisonOp.EQUALS, True, release=5)  # validate() refuses this
    assert condition(trigger, False, True) is False


# --- edge rules: crossings ---------------------------------------------------------

CROSSINGS = [
    (GT, 100, 90, 110, True),
    (GT, 100, 110, 120, False),  # already above: no crossing
    (GT, 100, 110, 90, False),
    (GT, 100, None, 110, True),  # an unknown old value counts as "did not pass"
    (GT, 100, "far", 110, True),
    (GT, 100, 90, None, False),
    (GE, 100, 99, 100, True),
    (GE, 100, 100, 100, False),
    (LT, 50, 60, 40, True),
    (LT, 50, 40, 30, False),
    (LE, 50, 51, 50, True),
    (LE, 50, 50, 49, False),
]


@pytest.mark.parametrize("comparison, value, old, new, fires", CROSSINGS)
def test_an_ordering_edge_trigger_fires_on_a_crossing(comparison, value, old, new, fires):
    assert edge_matches(edge(comparison, value), old, new) is fires


def test_the_first_four_comparisons_on_an_edge_trigger():
    assert edge_matches(edge(ComparisonOp.CHANGED_TO, True), False, True)
    assert not edge_matches(edge(ComparisonOp.CHANGED_TO, True), True, True)
    assert edge_matches(edge(ComparisonOp.CHANGED_FROM, True), True, False)
    assert edge_matches(edge(ComparisonOp.EQUALS, True), True, True)
    assert edge_matches(edge(ComparisonOp.NOT_EQUALS, True), False, False)
