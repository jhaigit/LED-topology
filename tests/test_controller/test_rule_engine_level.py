"""The rule engine's level rules (input_state, time_window), time windows
and cooldown, on the harness in rule_harness.py: time moves only when a
test moves it, and a scheduler pass happens when a test asks for one."""

import asyncio
import logging

import pytest

from ltp_controller.rules import (
    Action,
    ActionType,
    ComparisonOp,
    TimeWindow,
    Trigger,
    TriggerType,
)

from .rule_harness import DEVICE, ManualClock, make_engine, scheduler_pass, settle, state_of

ROUTE = "hall"
ON = ("enable_route", ROUTE)
OFF = ("disable_route", ROUTE)
ENABLE = [Action(type=ActionType.ENABLE_ROUTE, target_id=ROUTE)]
DISABLE = [Action(type=ActionType.DISABLE_ROUTE, target_id=ROUTE)]

# Thursday evening, outside the night window below; and inside it.
EVENING = "2026-12-10 18:00:10"
NIGHT_TIME = "2026-12-10 23:00:10"
NIGHT = TimeWindow("22:00", "06:00")

FOR_S, HOLD_S = 1, 300


@pytest.fixture
async def make():
    """Builds engines on the running loop and stops them afterwards.
    make(wall) gives a started engine; make(wall, start=False) one that the
    test starts itself with engine.start()."""
    made = []

    def build(wall: str = EVENING, start: bool = True):
        engine, parts = make_engine(ManualClock(wall))
        engine.set_event_loop(asyncio.get_running_loop())
        made.append(engine)
        if start:
            engine.start()
        return engine, parts

    yield build
    for engine in made:
        engine.stop()
    await settle()


def presence_rule(engine, *, for_s=0, hold_s=0, during=None, comparison=ComparisonOp.EQUALS):
    trigger = Trigger(
        TriggerType.INPUT_STATE, DEVICE, 0, comparison, True, for_s=for_s, hold_s=hold_s
    )
    return engine.create_rule(
        "Hall light follows presence", trigger, ENABLE, exit_actions=DISABLE, during=during
    )


def band_rule(engine):
    trigger = Trigger(TriggerType.INPUT_STATE, DEVICE, 1, ComparisonOp.GREATER_THAN, 30, release=20)
    return engine.create_rule("Band", trigger, ENABLE, exit_actions=DISABLE)


# --- the presence light -----------------------------------------------------------------


async def test_the_presence_light(make):
    engine, parts = make()
    rule = presence_rule(engine, for_s=FOR_S, hold_s=HOLD_S)
    assert state_of(engine, rule) is None  # nothing heard from the input yet

    parts.inputs.set(DEVICE, 0, True)
    await settle()
    assert state_of(engine, rule) == "waiting_on" and parts.log == []
    parts.clock.advance(FOR_S)
    await settle()
    assert state_of(engine, rule) == "on" and parts.log == [ON]
    assert rule.trigger_count == 1

    parts.inputs.set(DEVICE, 0, False)  # walks out
    await settle()
    assert state_of(engine, rule) == "waiting_off" and parts.log == [ON]
    assert engine.rule_status(rule.id)["seconds_left"] == HOLD_S
    parts.clock.advance(100)
    assert engine.rule_status(rule.id)["seconds_left"] == HOLD_S - 100

    parts.inputs.set(DEVICE, 0, True)  # ...and back within the hold
    await settle()
    assert state_of(engine, rule) == "on" and parts.log == [ON]  # nothing runs again
    assert engine.rule_status(rule.id)["seconds_left"] is None
    assert parts.clock.pending() == 0

    parts.inputs.set(DEVICE, 0, False)  # out for good: the hold starts afresh
    parts.clock.advance(HOLD_S - 1)
    await settle()
    assert parts.log == [ON]
    parts.clock.advance(1)
    await settle()
    assert state_of(engine, rule) == "off" and parts.log == [ON, OFF]
    assert rule.trigger_count == 1  # turning off is not a firing


async def test_a_blip_shorter_than_for_s_never_turns_the_rule_on(make):
    engine, parts = make()
    rule = presence_rule(engine, for_s=FOR_S)
    parts.inputs.set(DEVICE, 0, True)
    parts.clock.advance(FOR_S / 2)
    parts.inputs.set(DEVICE, 0, False)
    parts.clock.advance(10 * FOR_S)
    await settle()
    # The first value that decided was "true", so the rule began as off and
    # never left it: no actions, and no exit actions either.
    assert parts.log == [] and rule.trigger_count == 0
    assert state_of(engine, rule) == "off" and parts.clock.pending() == 0


async def test_the_state_carries_when_it_began(make):
    engine, parts = make()
    rule = presence_rule(engine)
    parts.inputs.set(DEVICE, 0, True)
    began = engine.rule_status(rule.id)["since"]
    parts.clock.advance(90)
    assert engine.rule_status(rule.id)["since"] == began  # no change of state since
    parts.inputs.set(DEVICE, 0, False)
    assert engine.rule_status(rule.id)["since"] == began + 90


# --- start, enable, edit: a rule with no state yet ------------------------------------------


async def test_a_start_with_the_condition_false_runs_the_full_hold_then_the_exit_actions(make):
    # A controller restart in the middle of a hold, with the room now empty.
    engine, parts = make(start=False)
    rule = presence_rule(engine, hold_s=HOLD_S)
    engine.start()
    assert state_of(engine, rule) is None  # the radar has not been heard yet
    parts.inputs.load(DEVICE, 0, False)  # its first value arrives
    assert state_of(engine, rule) == "waiting_off"
    parts.clock.advance(HOLD_S - 1)
    await settle()
    assert parts.log == []
    parts.clock.advance(1)
    await settle()
    assert parts.log == [OFF] and state_of(engine, rule) == "off"
    assert rule.trigger_count == 0


async def test_a_start_with_the_condition_true_turns_the_rule_on(make):
    engine, parts = make(start=False)
    rule = presence_rule(engine, for_s=FOR_S, hold_s=HOLD_S)
    engine.start()
    parts.inputs.load(DEVICE, 0, True)
    assert state_of(engine, rule) == "waiting_on"  # for_s applies at a start too
    parts.clock.advance(FOR_S)
    await settle()
    assert parts.log == [ON]


async def test_a_value_that_is_merely_read_fires_no_edge_rule(make):
    engine, parts = make()
    trigger = Trigger(TriggerType.INPUT_CHANGE, DEVICE, 0, ComparisonOp.EQUALS, True)
    rule = engine.create_rule("edge", trigger, ENABLE)
    parts.inputs.load(DEVICE, 0, True)
    await settle()
    assert rule.trigger_count == 0 and parts.log == []


async def test_a_rule_created_after_its_device_connected_gets_the_value_on_record(make):
    engine, parts = make()
    parts.inputs.know(DEVICE, 0, True)
    rule = presence_rule(engine)
    await settle()
    assert state_of(engine, rule) == "on" and parts.log == [ON]


async def test_a_value_read_again_while_on_changes_nothing(make):
    engine, parts = make()
    rule = presence_rule(engine, hold_s=HOLD_S)
    parts.inputs.set(DEVICE, 0, True)
    parts.inputs.load(DEVICE, 0, True)  # the radar reconnected, still someone there
    await settle()
    assert parts.log == [ON] and rule.trigger_count == 1


async def test_an_edit_starts_the_rule_afresh(make):
    engine, parts = make()
    rule = presence_rule(engine, hold_s=HOLD_S)
    parts.inputs.set(DEVICE, 0, True)
    parts.inputs.set(DEVICE, 0, False)
    parts.clock.advance(HOLD_S - 10)  # ten seconds of the hold left
    engine.update_rule(rule.id, name="renamed")
    # The old timer is gone; with the input false the rule is taken as "on,
    # condition false" again, and the full hold runs from the edit.
    assert parts.clock.pending() == 1
    assert engine.rule_status(rule.id)["seconds_left"] == HOLD_S
    parts.clock.advance(HOLD_S - 1)
    await settle()
    assert parts.log == [ON]
    parts.clock.advance(1)
    await settle()
    assert parts.log == [ON, OFF]


async def test_disabling_a_rule_cancels_its_timer_and_runs_nothing(make):
    engine, parts = make()
    rule = presence_rule(engine, hold_s=HOLD_S)
    parts.inputs.set(DEVICE, 0, True)
    parts.inputs.set(DEVICE, 0, False)
    assert parts.clock.pending() == 1
    engine.disable_rule(rule.id)
    assert parts.clock.pending() == 0
    parts.clock.advance(2 * HOLD_S)
    parts.inputs.set(DEVICE, 0, True)  # a disabled rule hears nothing
    await settle()
    assert parts.log == [ON]  # what it switched stays as it is
    assert state_of(engine, rule) is None


async def test_enabling_a_rule_evaluates_it_as_things_stand(make):
    engine, parts = make()
    rule = presence_rule(engine)
    parts.inputs.set(DEVICE, 0, True)
    engine.disable_rule(rule.id)
    engine.enable_rule(rule.id)
    await settle()
    assert parts.log == [ON, ON]  # on again: enable_route is safe to repeat
    assert state_of(engine, rule) == "on"


async def test_enabling_a_rule_that_is_enabled_keeps_its_state_and_timer(make):
    # Applying a scene enables every rule it lists, enabled or not.
    engine, parts = make()
    rule = presence_rule(engine, hold_s=HOLD_S)
    parts.inputs.set(DEVICE, 0, True)
    parts.inputs.set(DEVICE, 0, False)
    parts.clock.advance(100)
    engine.enable_rule(rule.id)
    await settle()
    assert parts.log == [ON]
    assert engine.rule_status(rule.id)["seconds_left"] == HOLD_S - 100


async def test_deleting_a_rule_cancels_its_timer_and_runs_nothing(make):
    engine, parts = make()
    rule = presence_rule(engine, hold_s=HOLD_S)
    parts.inputs.set(DEVICE, 0, True)
    parts.inputs.set(DEVICE, 0, False)
    engine.delete_rule(rule.id)
    assert parts.clock.pending() == 0
    parts.clock.advance(2 * HOLD_S)
    await settle()
    assert parts.log == [ON]
    assert engine.rule_status(rule.id) is None


async def test_stopping_the_engine_cancels_every_timer(make):
    engine, parts = make()
    presence_rule(engine, hold_s=HOLD_S)
    parts.inputs.set(DEVICE, 0, True)
    parts.inputs.set(DEVICE, 0, False)
    engine.stop()
    assert parts.clock.pending() == 0
    parts.clock.advance(2 * HOLD_S)
    await settle()
    assert parts.log == [ON]


# --- ordering of the two action lists --------------------------------------------------------


async def test_exit_actions_never_overtake_slow_actions(make):
    engine, parts = make()
    gate = asyncio.Event()

    async def slow_enable(route_id):
        await gate.wait()  # a set_control waiting out its timeout
        parts.log.append(("enable_route", route_id))
        return True

    parts.router.enable_route.side_effect = slow_enable
    presence_rule(engine)
    parts.inputs.set(DEVICE, 0, True)
    parts.inputs.set(DEVICE, 0, False)
    await settle()
    assert parts.log == []  # the exit actions wait their turn
    gate.set()
    await settle()
    assert parts.log == [ON, OFF]


async def test_an_edit_does_not_let_new_actions_overtake_old_ones(make):
    engine, parts = make()
    gate = asyncio.Event()

    async def slow_enable(route_id):
        await gate.wait()
        parts.log.append(("enable_route", route_id))
        return True

    parts.router.enable_route.side_effect = slow_enable
    rule = presence_rule(engine)
    parts.inputs.set(DEVICE, 0, True)
    await settle()
    parts.inputs.know(DEVICE, 0, False)
    engine.update_rule(rule.id, name="renamed")  # false now: the exit actions are queued
    await settle()
    assert parts.log == []
    gate.set()
    await settle()
    assert parts.log == [ON, OFF]


# --- thresholds ----------------------------------------------------------------------------------


async def test_hysteresis_on_above_30_off_again_only_below_20(make):
    engine, parts = make()
    rule = band_rule(engine)
    # The first value is inside the band and nothing is known of before: it
    # counts as false, and a rule whose first condition is false is brought
    # to "off" by its exit actions.
    parts.inputs.set(DEVICE, 1, 25)
    await settle()
    assert parts.log == [OFF] and state_of(engine, rule) == "off"
    for value in (31, 25, 20, 31, 22):
        parts.inputs.set(DEVICE, 1, value)
    await settle()
    assert parts.log == [OFF, ON] and state_of(engine, rule) == "on"
    parts.inputs.set(DEVICE, 1, 19)
    parts.inputs.set(DEVICE, 1, 25)  # back inside the band: stays off
    await settle()
    assert parts.log == [OFF, ON, OFF] and state_of(engine, rule) == "off"
    assert rule.trigger_count == 1


async def test_a_value_that_cannot_be_compared_changes_nothing_and_is_logged_once(make, caplog):
    engine, parts = make()
    with caplog.at_level(logging.INFO, logger="ltp_controller.rule_engine"):
        rule = band_rule(engine)  # no value yet: unknown
        for value in ("far", None, True):  # nor is any of these a number
            parts.inputs.set(DEVICE, 1, value)
        await settle()
    assert state_of(engine, rule) is None and parts.log == []
    assert parts.clock.pending() == 0
    assert len([r for r in caplog.records if "not known" in r.message]) == 1
    parts.inputs.set(DEVICE, 1, 31)
    await settle()
    assert parts.log == [ON]


async def test_an_unknown_value_while_on_does_not_turn_the_rule_off(make):
    engine, parts = make()
    rule = band_rule(engine)
    parts.inputs.set(DEVICE, 1, 31)
    parts.inputs.set(DEVICE, 1, "far")
    await settle()
    assert parts.log == [ON] and state_of(engine, rule) == "on"


async def test_an_edge_rule_with_an_ordering_comparison_fires_on_each_crossing(make):
    engine, parts = make()
    trigger = Trigger(TriggerType.INPUT_CHANGE, DEVICE, 1, ComparisonOp.GREATER_THAN, 100)
    rule = engine.create_rule("crossing", trigger, ENABLE)
    for value in (90, 110, 120, 105, 90, 101):
        parts.inputs.set(DEVICE, 1, value)
    await settle()
    assert rule.trigger_count == 2  # 90 -> 110 and 90 -> 101


async def test_cooldown_drops_matches_until_it_is_over(make):
    engine, parts = make()
    trigger = Trigger(
        TriggerType.INPUT_CHANGE, DEVICE, 0, ComparisonOp.CHANGED_TO, True, cooldown_s=10
    )
    rule = engine.create_rule("touch", trigger, ENABLE)

    def touch():
        parts.inputs.set(DEVICE, 0, True)
        parts.inputs.set(DEVICE, 0, False)

    touch()
    assert rule.trigger_count == 1
    parts.clock.advance(9.9)
    touch()
    assert rule.trigger_count == 1  # within the cooldown: dropped
    parts.clock.advance(0.1)
    touch()
    assert rule.trigger_count == 2  # counted from the last firing, not the dropped match
    parts.clock.advance(9.9)
    touch()
    assert rule.trigger_count == 2
    await settle()


# --- rules the engine will not run ----------------------------------------------------------------


async def test_a_rule_that_does_not_validate_is_not_created(make):
    engine, _ = make()
    bad = Trigger(TriggerType.INPUT_STATE, DEVICE, 1, ComparisonOp.GREATER_THAN, 30, release=40)
    with pytest.raises(ValueError, match="at or below"):
        engine.create_rule("bad", bad, ENABLE)
    assert engine.rules == []


async def test_an_update_that_does_not_validate_changes_nothing(make):
    engine, parts = make()
    rule = presence_rule(engine, hold_s=HOLD_S)
    parts.inputs.set(DEVICE, 0, True)
    edge = Trigger(TriggerType.INPUT_CHANGE, DEVICE, 0, ComparisonOp.EQUALS, True)
    with pytest.raises(ValueError, match="exit_actions apply"):
        engine.update_rule(rule.id, name="new name", trigger=edge)  # it has exit actions
    assert rule.name == "Hall light follows presence"
    assert rule.trigger.type == TriggerType.INPUT_STATE
    assert state_of(engine, rule) == "on"  # and it was not started afresh


async def test_update_can_set_and_remove_the_window_and_the_exit_actions(make):
    engine, _ = make()
    rule = presence_rule(engine)
    engine.update_rule(rule.id, during=NIGHT)
    assert rule.during == NIGHT
    engine.update_rule(rule.id, name="x")  # not mentioned: kept
    assert rule.during == NIGHT and rule.exit_actions == DISABLE
    engine.update_rule(rule.id, during=None, exit_actions=[])
    assert rule.during is None and rule.exit_actions == []


async def test_a_loaded_rule_that_does_not_validate_is_kept_shown_and_does_nothing(make):
    engine, parts = make(start=False)
    written = {
        "id": "bad",
        "name": "Hand-written",
        "trigger": {
            "type": "input_state",
            "sink_id": DEVICE,
            "input_id": 1,
            "comparison": "gt",
            "value": 30,
            "release": 40,  # the wrong side of the value
        },
        "actions": [{"type": "enable_route", "target_id": ROUTE}],
    }
    engine.load_from_config([written])
    engine.start()
    parts.inputs.set(DEVICE, 1, 50)
    await settle()
    assert parts.log == []
    status = engine.rule_status("bad")
    assert "at or below" in status["problem"] and status["state"] is None
    # Still in what "Save Config" writes, as it was written.
    assert engine.to_config()[0]["trigger"] == written["trigger"]


# --- time windows ------------------------------------------------------------------------------------


async def settled_outside(make, **rule_fields):
    """A started engine in the evening with the presence rule limited to
    the night, after the rule has found its state: outside its window the
    condition is false, so it began as "on, condition false" and its exit
    actions have run."""
    engine, parts = make(EVENING)
    rule = presence_rule(engine, during=NIGHT, **rule_fields)
    parts.clock.advance(rule.trigger.hold_s)
    await settle()
    assert parts.log == [OFF] and state_of(engine, rule) == "off"
    parts.log.clear()
    return engine, parts, rule


async def test_presence_outside_the_window_does_nothing(make):
    engine, parts, rule = await settled_outside(make, for_s=FOR_S, hold_s=HOLD_S)
    parts.inputs.set(DEVICE, 0, True)
    parts.clock.advance(10 * FOR_S)
    await scheduler_pass(engine)
    assert parts.log == [] and state_of(engine, rule) == "off"
    assert engine.rule_status(rule.id)["in_window"] is False
    assert parts.clock.pending() == 0


async def test_the_window_opening_with_presence_already_true_turns_the_rule_on(make):
    engine, parts, rule = await settled_outside(make, for_s=FOR_S, hold_s=HOLD_S)
    parts.inputs.set(DEVICE, 0, True)
    parts.clock.set_wall("2026-12-10 21:59:50")
    await scheduler_pass(engine)
    assert state_of(engine, rule) == "off"
    parts.clock.set_wall("2026-12-10 22:00:10")
    await scheduler_pass(engine)  # the first pass after the bound
    assert state_of(engine, rule) == "waiting_on"
    assert engine.rule_status(rule.id)["in_window"] is True
    parts.clock.advance(FOR_S)
    await settle()
    assert parts.log == [ON]


async def test_the_window_closing_while_on_runs_the_hold_then_the_exit_actions(make):
    engine, parts = make(NIGHT_TIME)
    rule = presence_rule(engine, hold_s=HOLD_S, during=NIGHT)
    parts.inputs.set(DEVICE, 0, True)
    await settle()
    assert parts.log == [ON]
    parts.clock.set_wall("2026-12-11 06:00:20")  # someone is still in the hall at 06:00
    await scheduler_pass(engine)
    assert state_of(engine, rule) == "waiting_off"
    parts.clock.advance(HOLD_S)
    await settle()
    assert parts.log == [ON, OFF] and state_of(engine, rule) == "off"
    parts.inputs.set(DEVICE, 0, True)  # still there: nothing, the window is closed
    await settle()
    assert parts.log == [ON, OFF]


async def test_presence_inside_the_window_works_as_without_one(make):
    engine, parts = make(NIGHT_TIME)
    presence_rule(engine, hold_s=HOLD_S, during=NIGHT)
    parts.inputs.set(DEVICE, 0, True)
    parts.inputs.set(DEVICE, 0, False)
    parts.clock.advance(HOLD_S)
    await settle()
    assert parts.log == [ON, OFF]


@pytest.mark.parametrize("wall, expected", [(NIGHT_TIME, [ON]), (EVENING, [OFF])])
async def test_a_start_inside_and_a_start_outside_the_window(make, wall, expected):
    engine, parts = make(wall, start=False)
    presence_rule(engine, during=NIGHT)
    parts.inputs.know(DEVICE, 0, True)  # someone is present either way
    engine.start()
    await settle()
    assert parts.log == expected


async def test_a_for_s_wait_that_outlasts_the_window_does_not_turn_the_rule_on(make):
    engine, parts = make("2026-12-11 05:59:50")
    rule = presence_rule(engine, for_s=30, during=NIGHT)
    parts.inputs.set(DEVICE, 0, True)
    assert state_of(engine, rule) == "waiting_on"
    parts.clock.advance(30)  # 06:00:20, and no scheduler pass has come round
    await settle()
    assert parts.log == [] and state_of(engine, rule) == "off"


async def test_an_edge_rule_fires_only_inside_its_window(make):
    engine, parts = make(EVENING)
    trigger = Trigger(TriggerType.INPUT_CHANGE, DEVICE, 0, ComparisonOp.CHANGED_TO, True)
    rule = engine.create_rule("edge at night", trigger, ENABLE, during=NIGHT)

    def press():
        parts.inputs.set(DEVICE, 0, True)
        parts.inputs.set(DEVICE, 0, False)

    press()
    assert rule.trigger_count == 0
    assert engine.rule_status(rule.id) == {"in_window": False}
    parts.clock.set_wall(NIGHT_TIME)
    press()
    assert rule.trigger_count == 1
    await settle()


def evening_rule(engine):
    trigger = Trigger(type=TriggerType.TIME_WINDOW, window=TimeWindow("18:00", "23:30"))
    return engine.create_rule("Porch light in the evening", trigger, ENABLE, exit_actions=DISABLE)


async def test_a_time_window_rule_follows_its_window(make):
    engine, parts = make("2026-12-10 17:59:40")
    rule = evening_rule(engine)
    await settle()
    assert parts.log == [OFF]  # created outside its window: brought to "off"
    parts.clock.set_wall("2026-12-10 18:00:10")
    await scheduler_pass(engine)
    assert parts.log == [OFF, ON] and state_of(engine, rule) == "on"
    parts.clock.set_wall("2026-12-10 23:29:50")
    await scheduler_pass(engine)
    assert parts.log == [OFF, ON]
    parts.clock.set_wall("2026-12-10 23:30:20")
    await scheduler_pass(engine)
    assert parts.log == [OFF, ON, OFF] and state_of(engine, rule) == "off"
    assert rule.trigger_count == 1


@pytest.mark.parametrize(
    "restarted_at, expected",
    [("2026-12-10 21:00:00", [ON]), ("2026-12-10 23:45:00", [OFF])],
)
async def test_a_time_window_rule_is_right_after_a_restart(make, restarted_at, expected):
    # Two cron rules ("on at 18:00", "off at 23:30") would have missed it.
    engine, parts = make(restarted_at, start=False)
    engine.load_from_config(
        [
            {
                "id": "porch",
                "name": "Porch light in the evening",
                "trigger": {"type": "time_window", "from": "18:00", "to": "23:30"},
                "actions": [{"type": "enable_route", "target_id": ROUTE}],
                "exit_actions": [{"type": "disable_route", "target_id": ROUTE}],
            }
        ]
    )
    engine.start()
    await settle()
    assert parts.log == expected


async def test_a_disabled_window_rule_is_left_alone_by_the_scheduler(make):
    engine, parts = make("2026-12-10 17:59:40")
    rule = evening_rule(engine)
    await settle()
    engine.disable_rule(rule.id)
    parts.clock.set_wall("2026-12-10 18:00:10")
    await scheduler_pass(engine)
    assert parts.log == [OFF] and state_of(engine, rule) is None


# --- unreachable devices: stale_s ---------------------------------------------------------------------

STALE_S = 60


def guarded_presence_rule(engine, hold_s=HOLD_S, stale_s=STALE_S):
    trigger = Trigger(
        TriggerType.INPUT_STATE, DEVICE, 0, ComparisonOp.EQUALS, True,
        hold_s=hold_s, stale_s=stale_s,
    )  # fmt: skip
    return engine.create_rule("Hall light", trigger, ENABLE, exit_actions=DISABLE)


async def test_a_device_that_stays_unreachable_turns_the_rule_off_after_stale_s_and_hold_s(make):
    engine, parts = make()
    rule = guarded_presence_rule(engine)
    parts.inputs.set(DEVICE, 0, True)
    await settle()
    assert state_of(engine, rule) == "on"

    parts.inputs.disconnect(DEVICE)  # the radar loses power with someone in the room
    parts.clock.advance(STALE_S - 1)
    await settle()
    assert state_of(engine, rule) == "on" and "unreachable" not in engine.rule_status(rule.id)

    parts.clock.advance(1)
    await settle()
    assert state_of(engine, rule) == "waiting_off"  # the hold runs as usual
    assert engine.rule_status(rule.id)["unreachable"] is True
    assert engine.rule_status(rule.id)["seconds_left"] == HOLD_S
    parts.clock.advance(HOLD_S)
    await settle()
    assert state_of(engine, rule) == "off" and parts.log == [ON, OFF]
    assert parts.clock.pending() == 0


async def test_a_device_back_within_stale_s_changes_nothing(make):
    engine, parts = make()
    rule = guarded_presence_rule(engine)
    parts.inputs.set(DEVICE, 0, True)
    parts.inputs.disconnect(DEVICE)
    parts.clock.advance(STALE_S - 1)
    parts.inputs.reconnect(DEVICE, {0: True})
    assert parts.clock.pending() == 0
    parts.clock.advance(10 * STALE_S)
    await settle()
    assert state_of(engine, rule) == "on" and parts.log == [ON]

    parts.inputs.disconnect(DEVICE)  # a second gap is counted from its own start
    parts.clock.advance(STALE_S - 1)
    await settle()
    assert state_of(engine, rule) == "on"
    parts.clock.advance(1)
    await settle()
    assert state_of(engine, rule) == "waiting_off"


async def test_a_device_back_during_the_hold_with_presence_keeps_the_rule_on(make):
    engine, parts = make()
    rule = guarded_presence_rule(engine)
    parts.inputs.set(DEVICE, 0, True)
    parts.inputs.disconnect(DEVICE)
    parts.clock.advance(STALE_S + 100)
    await settle()
    assert state_of(engine, rule) == "waiting_off"

    parts.inputs.reconnect(DEVICE, {0: True})
    await settle()
    assert state_of(engine, rule) == "on" and parts.log == [ON]  # nothing ran again
    assert "unreachable" not in engine.rule_status(rule.id)
    assert parts.clock.pending() == 0


async def test_a_device_back_during_the_hold_without_presence_does_not_restart_the_hold(make):
    engine, parts = make()
    rule = guarded_presence_rule(engine)
    parts.inputs.set(DEVICE, 0, True)
    parts.inputs.disconnect(DEVICE)
    parts.clock.advance(STALE_S + 100)
    parts.inputs.reconnect(DEVICE, {0: False})
    await settle()
    assert state_of(engine, rule) == "waiting_off"
    assert engine.rule_status(rule.id)["seconds_left"] == HOLD_S - 100
    parts.clock.advance(HOLD_S - 100)
    await settle()
    assert parts.log == [ON, OFF]


async def test_the_value_from_before_the_gap_is_not_taken_for_the_current_one(make):
    engine, parts = make()
    rule = guarded_presence_rule(engine)
    parts.inputs.set(DEVICE, 0, True)  # the last value heard: someone there
    parts.inputs.disconnect(DEVICE)
    parts.clock.advance(STALE_S + HOLD_S)
    await settle()
    assert parts.log == [ON, OFF]

    parts.inputs.reconnect(DEVICE, {0: False})  # back, and the room is empty
    await settle()
    assert state_of(engine, rule) == "off" and parts.log == [ON, OFF]  # no flash of light


async def test_without_stale_s_an_unreachable_device_keeps_its_last_value(make):
    engine, parts = make()
    rule = presence_rule(engine, hold_s=HOLD_S)
    parts.inputs.set(DEVICE, 0, True)
    parts.inputs.disconnect(DEVICE)
    parts.clock.advance(100 * STALE_S)
    await settle()
    assert state_of(engine, rule) == "on" and parts.log == [ON]
    assert parts.clock.pending() == 0


async def test_a_device_never_heard_counts_as_unreachable_from_the_start(make):
    engine, parts = make(start=False)
    parts.inputs.disconnect(DEVICE, tell=False)  # was never there: nothing to report
    engine.load_from_config(
        [
            {
                "id": "hall",
                "name": "Hall light",
                "trigger": {
                    "type": "input_state", "sink_id": DEVICE, "input_id": 0,
                    "comparison": "eq", "value": True, "hold_s": HOLD_S, "stale_s": STALE_S,
                },
                "actions": [{"type": "enable_route", "target_id": ROUTE}],
                "exit_actions": [{"type": "disable_route", "target_id": ROUTE}],
            }
        ]
    )  # fmt: skip
    engine.start()
    rule = engine.rules[0]
    parts.clock.advance(STALE_S - 1)
    await settle()
    assert state_of(engine, rule) is None and parts.log == []  # still waiting for it

    # After stale_s its condition is known, and false: as for any rule that
    # starts false, the full hold and then the exit actions.
    parts.clock.advance(1)
    await settle()
    assert state_of(engine, rule) == "waiting_off"
    parts.clock.advance(HOLD_S)
    await settle()
    assert parts.log == [OFF]

    parts.inputs.reconnect(DEVICE, {0: True})  # it turns up at last
    await settle()
    assert state_of(engine, rule) == "on" and parts.log == [OFF, ON]


async def test_a_rule_made_while_its_device_is_unreachable_counts_from_when_it_went(make):
    engine, parts = make()
    parts.inputs.know(DEVICE, 0, True)
    parts.inputs.disconnect(DEVICE)
    parts.clock.advance(STALE_S - 20)
    rule = guarded_presence_rule(engine)  # the last value heard still counts...
    await settle()
    assert state_of(engine, rule) == "on" and parts.log == [ON]
    parts.clock.advance(20)  # ...until the device has been gone for stale_s in all
    await settle()
    assert state_of(engine, rule) == "waiting_off"

    late = guarded_presence_rule(engine)  # made after that: off from the first look
    await settle()
    assert state_of(engine, late) == "waiting_off"
    assert engine.rule_status(late.id)["unreachable"] is True


async def test_a_drop_nobody_reported_is_found_at_the_next_look(make):
    engine, parts = make()
    rule = guarded_presence_rule(engine)
    parts.inputs.set(DEVICE, 0, True)
    await settle()
    parts.inputs.disconnect(DEVICE, tell=False)
    engine.update_rule(rule.id, name="Hall light, renamed")  # any look at the rule
    parts.clock.advance(STALE_S)
    await settle()
    assert state_of(engine, rule) == "waiting_off"


async def test_an_unreachable_device_lets_go_of_a_band(make):
    engine, parts = make()
    trigger = Trigger(
        TriggerType.INPUT_STATE, DEVICE, 1, ComparisonOp.GREATER_THAN, 30,
        release=20, stale_s=STALE_S,
    )  # fmt: skip
    rule = engine.create_rule("Band", trigger, ENABLE, exit_actions=DISABLE)
    parts.inputs.set(DEVICE, 1, 35)
    parts.inputs.disconnect(DEVICE)
    parts.clock.advance(STALE_S)
    await settle()
    assert state_of(engine, rule) == "off" and parts.log == [ON, OFF]

    parts.inputs.reconnect(DEVICE, {1: 25})  # inside the band: stays off
    await settle()
    assert state_of(engine, rule) == "off" and parts.log == [ON, OFF]
    parts.inputs.set(DEVICE, 1, 31)
    await settle()
    assert parts.log == [ON, OFF, ON]


@pytest.mark.parametrize("change", ["disable", "delete", "stop"])
async def test_the_wait_for_stale_s_ends_with_the_rule(make, change):
    engine, parts = make()
    rule = guarded_presence_rule(engine)
    parts.inputs.set(DEVICE, 0, True)
    parts.inputs.disconnect(DEVICE)
    await settle()
    assert parts.clock.pending() == 1
    if change == "disable":
        engine.disable_rule(rule.id)
    elif change == "delete":
        engine.delete_rule(rule.id)
    else:
        engine.stop()
    assert parts.clock.pending() == 0
    parts.clock.advance(STALE_S + HOLD_S)
    await settle()
    assert parts.log == [ON]
