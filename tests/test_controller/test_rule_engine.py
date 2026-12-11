"""Tests for the rule engine: cron fields, then the engine as a whole on the
harness in rule_harness.py (which input events fire a rule, how actions run,
the scheduler's passes, and where rule changes are handled)."""

import asyncio
import threading
import time

import pytest

from ltp_controller.rule_engine import _cron_field_matches
from ltp_controller.rules import (
    Action,
    ActionType,
    ComparisonOp,
    TimeWindow,
    Trigger,
    TriggerType,
)

from .rule_harness import (
    DEVICE,
    ManualClock,
    make_engine,
    scheduler_pass,
    settle,
    state_of,
    until,
)


class TestCronFieldMatches:
    def test_wildcard(self):
        assert _cron_field_matches("*", 0) is True
        assert _cron_field_matches("*", 30) is True
        assert _cron_field_matches("*", 59) is True

    def test_exact(self):
        assert _cron_field_matches("5", 5) is True
        assert _cron_field_matches("5", 6) is False
        assert _cron_field_matches("0", 0) is True

    def test_list(self):
        assert _cron_field_matches("1,5,10", 1) is True
        assert _cron_field_matches("1,5,10", 5) is True
        assert _cron_field_matches("1,5,10", 10) is True
        assert _cron_field_matches("1,5,10", 3) is False

    def test_range(self):
        assert _cron_field_matches("5-10", 5) is True
        assert _cron_field_matches("5-10", 7) is True
        assert _cron_field_matches("5-10", 10) is True
        assert _cron_field_matches("5-10", 4) is False
        assert _cron_field_matches("5-10", 11) is False

    def test_wildcard_step(self):
        assert _cron_field_matches("*/5", 0) is True
        assert _cron_field_matches("*/5", 5) is True
        assert _cron_field_matches("*/5", 10) is True
        assert _cron_field_matches("*/5", 15) is True
        assert _cron_field_matches("*/5", 3) is False
        assert _cron_field_matches("*/5", 7) is False

    def test_range_step(self):
        assert _cron_field_matches("0-20/5", 0) is True
        assert _cron_field_matches("0-20/5", 5) is True
        assert _cron_field_matches("0-20/5", 10) is True
        assert _cron_field_matches("0-20/5", 20) is True
        assert _cron_field_matches("0-20/5", 25) is False
        assert _cron_field_matches("0-20/5", 3) is False

    def test_range_step_nonzero_start(self):
        assert _cron_field_matches("2-14/4", 2) is True
        assert _cron_field_matches("2-14/4", 6) is True
        assert _cron_field_matches("2-14/4", 10) is True
        assert _cron_field_matches("2-14/4", 14) is True
        assert _cron_field_matches("2-14/4", 4) is False
        assert _cron_field_matches("2-14/4", 8) is False

    def test_step_with_exact_match(self):
        assert _cron_field_matches("*/15", 0) is True
        assert _cron_field_matches("*/15", 15) is True
        assert _cron_field_matches("*/15", 30) is True
        assert _cron_field_matches("*/15", 45) is True
        assert _cron_field_matches("*/15", 1) is False

    def test_list_with_ranges(self):
        assert _cron_field_matches("1-3,7-9", 2) is True
        assert _cron_field_matches("1-3,7-9", 8) is True
        assert _cron_field_matches("1-3,7-9", 5) is False

    def test_zero_and_boundary_values(self):
        assert _cron_field_matches("0", 0) is True
        assert _cron_field_matches("59", 59) is True
        assert _cron_field_matches("23", 23) is True

    def test_step_1(self):
        assert _cron_field_matches("*/1", 0) is True
        assert _cron_field_matches("*/1", 59) is True

    def test_large_step(self):
        assert _cron_field_matches("*/30", 0) is True
        assert _cron_field_matches("*/30", 30) is True
        assert _cron_field_matches("*/30", 15) is False


# --- the engine on the harness ------------------------------------------------

CHANGED_TO = ComparisonOp.CHANGED_TO
CHANGED_FROM = ComparisonOp.CHANGED_FROM
EQUALS = ComparisonOp.EQUALS
NOT_EQUALS = ComparisonOp.NOT_EQUALS

ROUTE = "hall"
ENABLE = [Action(type=ActionType.ENABLE_ROUTE, target_id=ROUTE)]


def input_rule(engine, kind, comparison, value, actions=None, input_id=0, device=DEVICE):
    return engine.create_rule(
        f"{kind.value} {comparison.value} {value!r}",
        Trigger(type=kind, sink_id=device, input_id=input_id, comparison=comparison, value=value),
        actions or ENABLE,
    )


def schedule_rule(engine, cron, **trigger_fields):
    return engine.create_rule(
        f"at {cron}", Trigger(type=TriggerType.SCHEDULE, cron=cron, **trigger_fields), ENABLE
    )


@pytest.fixture
async def rig():
    """A started engine whose scheduler never comes round (30 s passes)."""
    engine, parts = make_engine()
    engine.set_event_loop(asyncio.get_running_loop())
    engine.start()
    try:
        yield engine, parts
    finally:
        engine.stop()
        await settle()


# Which events fire an edge rule: (comparison, rule value, old, new, fires).
CHANGE_CASES = [
    (CHANGED_TO, True, False, True, True),
    (CHANGED_TO, True, None, True, True),  # first value heard counts as a change to it
    (CHANGED_TO, True, True, True, False),
    (CHANGED_TO, True, True, False, False),
    (CHANGED_TO, "near", "middle", "near", True),
    (CHANGED_FROM, True, True, False, True),
    (CHANGED_FROM, True, True, True, False),
    (CHANGED_FROM, True, False, True, False),
    (CHANGED_FROM, True, None, False, False),
    (EQUALS, True, False, True, True),
    (EQUALS, True, True, True, True),  # whatever the old value was
    (EQUALS, True, True, False, False),
    (EQUALS, 5, 4, 5.0, True),  # the rule form sends numbers as floats
    (EQUALS, True, 0, 1, True),  # plain Python equality: 1 == True
    (NOT_EQUALS, True, True, False, True),
    (NOT_EQUALS, True, False, False, True),  # whatever the old value was
    (NOT_EQUALS, True, False, True, False),
]


@pytest.mark.parametrize("comparison, value, old, new, fires", CHANGE_CASES)
async def test_which_events_fire_an_input_change_rule(rig, comparison, value, old, new, fires):
    engine, parts = rig
    rule = input_rule(engine, TriggerType.INPUT_CHANGE, comparison, value)
    parts.inputs.emit(DEVICE, 0, old, new)
    await settle()
    assert rule.trigger_count == (1 if fires else 0)
    assert parts.log == ([("enable_route", ROUTE)] if fires else [])


# A level rule looks at the new value only; the two "changed" comparisons
# read as "equals" and "does not equal".
STATE_CASES = [
    (EQUALS, True, False, True, True),
    (EQUALS, True, True, True, True),
    (EQUALS, True, True, False, False),
    (CHANGED_TO, True, True, True, True),
    (CHANGED_TO, True, True, False, False),
    (NOT_EQUALS, True, True, False, True),
    (NOT_EQUALS, True, False, False, True),
    (NOT_EQUALS, True, False, True, False),
    (CHANGED_FROM, True, False, False, True),
    (CHANGED_FROM, True, True, True, False),
]


@pytest.mark.parametrize("comparison, value, old, new, fires", STATE_CASES)
async def test_which_events_fire_an_input_state_rule(rig, comparison, value, old, new, fires):
    engine, parts = rig
    rule = input_rule(engine, TriggerType.INPUT_STATE, comparison, value)
    parts.inputs.emit(DEVICE, 0, old, new)
    await settle()
    assert rule.trigger_count == (1 if fires else 0)
    assert parts.log == ([("enable_route", ROUTE)] if fires else [])


async def test_an_input_state_rule_runs_its_actions_once_while_its_condition_holds(rig):
    # Before level rules had a state, this fired on every matching event.
    engine, parts = rig
    rule = input_rule(engine, TriggerType.INPUT_STATE, EQUALS, True)
    for _ in range(3):
        parts.inputs.set(DEVICE, 0, True)
    await settle()
    assert rule.trigger_count == 1
    assert parts.log == [("enable_route", ROUTE)]
    parts.inputs.set(DEVICE, 0, False)
    parts.inputs.set(DEVICE, 0, True)  # true again after being false: on again
    await settle()
    assert rule.trigger_count == 2


async def test_a_rule_hears_only_its_own_input(rig):
    engine, parts = rig
    rule = input_rule(engine, TriggerType.INPUT_CHANGE, CHANGED_TO, True, input_id=2)
    parts.inputs.emit(DEVICE, 1, False, True)  # another input of the device
    parts.inputs.emit("dev-2", 2, False, True)  # the same input number elsewhere
    await settle()
    assert rule.trigger_count == 0
    parts.inputs.emit(DEVICE, 2, False, True)
    await settle()
    assert rule.trigger_count == 1


async def test_a_disabled_rule_does_not_fire_and_an_enabled_one_does_again(rig):
    engine, parts = rig
    rule = input_rule(engine, TriggerType.INPUT_CHANGE, CHANGED_TO, True)
    engine.disable_rule(rule.id)
    parts.inputs.emit(DEVICE, 0, False, True)
    await settle()
    assert rule.trigger_count == 0 and parts.log == []
    engine.enable_rule(rule.id)
    parts.inputs.emit(DEVICE, 0, False, True)
    await settle()
    assert rule.trigger_count == 1


async def test_a_schedule_rule_ignores_input_events(rig):
    engine, parts = rig
    rule = schedule_rule(engine, "0 18 * * *")
    parts.inputs.emit("", 0, False, True)  # a schedule trigger's device and input are "" and 0
    await settle()
    assert rule.trigger_count == 0


async def test_firing_records_when_and_how_often(rig):
    engine, parts = rig
    rule = input_rule(engine, TriggerType.INPUT_CHANGE, CHANGED_TO, True)
    assert rule.last_triggered is None
    parts.inputs.emit(DEVICE, 0, False, True)
    parts.inputs.emit(DEVICE, 0, False, True)
    await settle()
    assert rule.trigger_count == 2
    assert rule.last_triggered is not None


async def test_actions_run_in_order_and_one_that_cannot_run_is_skipped(rig):
    engine, parts = rig
    actions = [
        Action(type=ActionType.ENABLE_ROUTE, target_id="a"),
        # No such sink: logged, nothing sent.
        Action(type=ActionType.SET_CONTROL, target_id="gone", control_id="brightness", value=5),
        Action(type=ActionType.DISABLE_ROUTE, target_id="b"),
    ]
    input_rule(engine, TriggerType.INPUT_CHANGE, CHANGED_TO, True, actions=actions)
    parts.inputs.emit(DEVICE, 0, False, True)
    await settle()
    assert parts.log == [("enable_route", "a"), ("disable_route", "b")]
    parts.controller.set_device_control.assert_not_awaited()


async def test_an_action_that_raises_does_not_stop_the_ones_after_it(rig):
    engine, parts = rig
    parts.router.enable_route.side_effect = RuntimeError("route is on fire")
    actions = [
        Action(type=ActionType.ENABLE_ROUTE, target_id="a"),
        Action(type=ActionType.DISABLE_ROUTE, target_id="b"),
    ]
    input_rule(engine, TriggerType.INPUT_CHANGE, CHANGED_TO, True, actions=actions)
    parts.inputs.emit(DEVICE, 0, False, True)
    await settle()
    assert parts.log == [("disable_route", "b")]


# --- the scheduler --------------------------------------------------------------

# Seconds between passes in these tests, so a pass does not take 30 s.
FAST_TICK_S = 0.005
# Long enough for a dozen passes: what "it did not fire" waits before saying so.
SEVERAL_PASSES_S = 12 * FAST_TICK_S


@pytest.fixture
async def sched():
    """A started engine with fast scheduler passes and a clock the test sets.
    The clock starts on Thursday 2026-12-10 at 18:00:10."""
    engine, parts = make_engine(ManualClock("2026-12-10 18:00:10"))
    engine.SCHEDULE_TICK_S = FAST_TICK_S
    engine.set_event_loop(asyncio.get_running_loop())
    engine.start()
    try:
        yield engine, parts
    finally:
        engine.stop()
        await settle()


async def fires_once_or_not_at_all(rule, fires):
    """Give the scheduler several passes; the rule has then fired once, or never."""
    if fires:
        await until(lambda: rule.trigger_count >= 1, f"rule '{rule.name}' fired")
    await asyncio.sleep(SEVERAL_PASSES_S)
    assert rule.trigger_count == (1 if fires else 0)


async def test_a_schedule_rule_fires_once_in_its_minute(sched):
    engine, parts = sched
    rule = schedule_rule(engine, "0 18 * * *")
    await until(lambda: rule.trigger_count == 1, "the 18:00 rule fired")
    parts.clock.advance(30)  # 18:00:40, the same minute
    await asyncio.sleep(SEVERAL_PASSES_S)
    assert rule.trigger_count == 1
    assert parts.log == [("enable_route", ROUTE)]


async def test_a_schedule_rule_fires_again_the_next_day(sched):
    engine, parts = sched
    rule = schedule_rule(engine, "0 18 * * *")
    await until(lambda: rule.trigger_count == 1, "the first day")
    parts.clock.set_wall("2026-12-11 18:00:05")
    await until(lambda: rule.trigger_count == 2, "the second day")


async def test_a_schedule_rule_does_not_fire_in_another_minute(sched):
    engine, parts = sched
    parts.clock.set_wall("2026-12-10 18:01:00")
    rule = schedule_rule(engine, "0 18 * * *")
    await asyncio.sleep(SEVERAL_PASSES_S)
    assert rule.trigger_count == 0


@pytest.mark.parametrize(
    "days, fires",
    [(["thu"], True), (["Thursday"], True), (["mon", "fri"], False), (None, True)],
)
async def test_the_day_list_limits_a_schedule_rule(sched, days, fires):
    engine, _ = sched
    rule = schedule_rule(engine, "0 18 * * *", days=days)
    await fires_once_or_not_at_all(rule, fires)


@pytest.mark.parametrize(
    "day_of_week, fires", [("3", True), ("4", False), ("0-4", True), ("5,6", False)]
)
async def test_cron_day_of_week_counts_monday_as_zero(sched, day_of_week, fires):
    engine, _ = sched  # the clock is on a Thursday
    rule = schedule_rule(engine, f"0 18 * * {day_of_week}")
    await fires_once_or_not_at_all(rule, fires)


async def test_a_cron_without_five_fields_never_fires(sched):
    engine, _ = sched
    rule = schedule_rule(engine, "0 18 * *")
    await asyncio.sleep(SEVERAL_PASSES_S)
    assert rule.trigger_count == 0


async def test_a_disabled_schedule_rule_does_not_fire(sched):
    engine, _ = sched
    rule = schedule_rule(engine, "0 18 * * *")
    engine.disable_rule(rule.id)
    await asyncio.sleep(SEVERAL_PASSES_S)
    assert rule.trigger_count == 0


async def test_a_rule_the_scheduler_cannot_read_does_not_stop_the_others(sched):
    engine, _ = sched
    broken = schedule_rule(engine, "x 18 * * *")  # not a number: raises inside the pass
    good = schedule_rule(engine, "0 18 * * *")
    await until(lambda: good.trigger_count == 1, "the readable rule fired")
    assert broken.trigger_count == 0


async def test_jitter_delays_the_firing_by_a_random_part_of_its_minutes(sched, monkeypatch):
    engine, _ = sched
    asked = []
    delay_s = 0.08

    def uniform(low, high):
        asked.append((low, high))
        return delay_s

    monkeypatch.setattr("ltp_controller.rule_engine.random.uniform", uniform)
    loop = asyncio.get_running_loop()
    started = loop.time()
    rule = schedule_rule(engine, "0 18 * * *", jitter_minutes=5)
    await until(lambda: asked, "the scheduler matched the rule")
    assert rule.trigger_count == 0  # matched, not yet fired
    await until(lambda: rule.trigger_count == 1, "the delayed firing")
    assert loop.time() - started >= delay_s
    assert asked == [(0, 300)]  # once, between 0 and 5 minutes in seconds
    await asyncio.sleep(SEVERAL_PASSES_S)
    assert rule.trigger_count == 1


async def test_editing_a_schedule_rule_in_the_minute_it_fired_does_not_fire_it_again(sched):
    engine, _ = sched
    rule = schedule_rule(engine, "0 18 * * *")
    await until(lambda: rule.trigger_count == 1, "the rule fired")
    engine.update_rule(rule.id, name="renamed")
    engine.disable_rule(rule.id)
    engine.enable_rule(rule.id)
    await asyncio.sleep(SEVERAL_PASSES_S)
    assert rule.trigger_count == 1


# --- rule changes are handled on the event loop ----------------------------------


def spy_on_rule_changes(engine):
    """Record (thread, rule id, deleted) for every _rule_changed call."""
    seen = []
    original = engine._rule_changed

    def spy(rule_id, deleted=False):
        seen.append((threading.get_ident(), rule_id, deleted))
        original(rule_id, deleted)

    engine._rule_changed = spy
    return seen


async def test_changes_from_a_web_thread_are_handled_on_the_loop(rig):
    engine, _ = rig
    seen = spy_on_rule_changes(engine)

    def as_a_web_request_does():
        rule = input_rule(engine, TriggerType.INPUT_CHANGE, CHANGED_TO, True)
        engine.update_rule(rule.id, name="renamed")
        engine.disable_rule(rule.id)
        engine.enable_rule(rule.id)
        engine.delete_rule(rule.id)
        return rule.id

    rule_id = await asyncio.to_thread(as_a_web_request_does)
    await settle()
    loop_thread = threading.get_ident()
    assert [thread for thread, _, _ in seen] == [loop_thread] * 5
    assert [(rid, deleted) for _, rid, deleted in seen] == [
        (rule_id, False),
        (rule_id, False),
        (rule_id, False),
        (rule_id, False),
        (rule_id, True),
    ]


async def test_a_change_made_on_the_loop_is_handled_at_once(rig):
    engine, _ = rig
    seen = spy_on_rule_changes(engine)
    rule = input_rule(engine, TriggerType.INPUT_CHANGE, CHANGED_TO, True)
    assert [(rid, deleted) for _, rid, deleted in seen] == [(rule.id, False)]


def test_a_change_before_the_engine_has_a_loop_is_handled_at_once():
    engine, _ = make_engine()  # never started: as while loading the config
    seen = spy_on_rule_changes(engine)
    rule = input_rule(engine, TriggerType.INPUT_CHANGE, CHANGED_TO, True)
    engine.delete_rule(rule.id)
    assert [(rid, deleted) for _, rid, deleted in seen] == [(rule.id, False), (rule.id, True)]


async def test_changing_a_rule_that_is_not_there_reports_nothing(rig):
    engine, _ = rig
    seen = spy_on_rule_changes(engine)
    assert engine.update_rule("no-such-rule", name="x") is None
    assert engine.enable_rule("no-such-rule") is False
    assert engine.disable_rule("no-such-rule") is False
    assert engine.delete_rule("no-such-rule") is False
    assert seen == []


async def test_deleting_a_schedule_rule_drops_its_fired_mark(sched):
    engine, _ = sched
    rule = schedule_rule(engine, "0 18 * * *")
    await until(lambda: rule.trigger_count == 1, "the rule fired")
    # The mark is engine-internal; nothing outside shows a leak of them.
    assert rule.id in engine._last_schedule_check
    engine.delete_rule(rule.id)
    assert rule.id not in engine._last_schedule_check


def test_rules_loaded_from_the_config_are_reported_too():
    engine, _ = make_engine()
    seen = spy_on_rule_changes(engine)
    trigger = Trigger(TriggerType.INPUT_CHANGE, DEVICE, 0, CHANGED_TO, True)
    engine.load_from_config(
        [
            {"id": "r1", "name": "one", "trigger": trigger.to_dict(), "actions": []},
            {"id": "r2", "name": "two", "trigger": {"type": "no such type"}, "actions": []},
            {"id": "r3", "name": "three", "trigger": trigger.to_dict(), "actions": []},
        ]
    )
    # The unreadable one is left out.
    assert [rule.id for rule in engine.rules] == ["r1", "r3"]
    assert [(rid, deleted) for _, rid, deleted in seen] == [("r1", False), ("r3", False)]


# --- the scheduler's repairs: passes made by hand, time set by the test -------------------


@pytest.fixture
async def timed():
    """Builds a started engine whose scheduler never comes round by itself
    (30 s): the test moves the clock and asks for each pass."""
    made = []

    def build(wall: str):
        engine, parts = make_engine(ManualClock(wall))
        engine.set_event_loop(asyncio.get_running_loop())
        made.append(engine)
        engine.start()
        return engine, parts

    yield build
    for engine in made:
        engine.stop()
    await settle()


@pytest.fixture
def zone(monkeypatch):
    """Sets the process's time zone for a test: zone("UTC")."""

    def set_zone(name: str) -> None:
        monkeypatch.setenv("TZ", name)
        time.tzset()

    yield set_zone
    monkeypatch.undo()
    time.tzset()


# Central European time written out, so the test needs no zone files:
# summer time from the last Sunday of March, 02:00, to the last Sunday of
# October, 03:00. In 2026 those are 29 March and 25 October.
CENTRAL_EUROPE = "CET-1CEST,M3.5.0,M10.5.0/3"


async def test_a_late_pass_still_fires(timed):
    engine, parts = timed("2026-12-10 17:58:50")
    rule = schedule_rule(engine, "0 18 * * *")
    await scheduler_pass(engine)
    assert rule.trigger_count == 0
    parts.clock.advance(150)  # the loop stalled: the next pass comes at 18:01:20
    await scheduler_pass(engine)
    assert rule.trigger_count == 1
    await scheduler_pass(engine)
    parts.clock.advance(30)
    await scheduler_pass(engine)
    assert rule.trigger_count == 1


async def test_a_pass_looks_back_five_minutes_and_no_further(timed):
    engine, parts = timed("2026-12-10 17:58:50")
    just_inside = schedule_rule(engine, "4 18 * * *")
    just_outside = schedule_rule(engine, "3 18 * * *")
    await scheduler_pass(engine)
    parts.clock.advance(10 * 60 + 30)  # 18:09:20: looks at 18:04 to 18:09
    await scheduler_pass(engine)
    assert just_inside.trigger_count == 1
    assert just_outside.trigger_count == 0  # that moment is gone


async def test_a_late_pass_fires_a_rule_once_however_many_minutes_matched(timed):
    engine, parts = timed("2026-12-10 17:58:50")
    every_minute = schedule_rule(engine, "* * * * *")
    await scheduler_pass(engine)
    assert every_minute.trigger_count == 1
    parts.clock.advance(4 * 60)  # four minutes missed
    await scheduler_pass(engine)
    assert every_minute.trigger_count == 2
    parts.clock.advance(60)
    await scheduler_pass(engine)
    assert every_minute.trigger_count == 3


async def test_the_first_pass_after_a_start_looks_at_the_current_minute_only(timed):
    engine, _ = timed("2026-12-10 18:01:10")
    rule = schedule_rule(engine, "0 18 * * *")
    await scheduler_pass(engine)
    assert rule.trigger_count == 0  # 18:00 passed while the controller was not running


async def test_the_hour_the_clocks_repeat_fires_once(zone, timed):
    zone(CENTRAL_EUROPE)
    engine, parts = timed("2026-10-25 01:59:30")  # still summer time
    rule = schedule_rule(engine, "30 2 * * *")
    hourly = schedule_rule(engine, "0 * * * *")
    fired: dict[str, list[str]] = {"rule": [], "hourly": []}
    counts = {"rule": 0, "hourly": 0}
    for _ in range(3 * 60):  # a pass a minute for three hours, to 03:59 winter time
        parts.clock.advance(60)
        await scheduler_pass(engine)
        for name, r in (("rule", rule), ("hourly", hourly)):
            if r.trigger_count > counts[name]:
                counts[name] = r.trigger_count
                fired[name].append(time.strftime("%H:%M %Z", parts.clock.localtime()))
    assert time.strftime("%H:%M %Z", parts.clock.localtime()) == "03:59 CET"
    # Before the repair both fired a second time an hour later, when the
    # wall clock showed 02:30 and 02:00 again.
    assert fired["rule"] == ["02:30 CEST"]
    assert fired["hourly"] == ["02:00 CEST", "03:00 CET"]


async def test_a_time_in_the_hour_the_clocks_skip_fires_just_after_the_jump(zone, timed):
    zone(CENTRAL_EUROPE)
    engine, parts = timed("2026-03-29 01:59:30")
    skipped = schedule_rule(engine, "30 2 * * *")  # 02:30 does not exist that night
    after = schedule_rule(engine, "0 3 * * *")
    other = schedule_rule(engine, "30 4 * * *")
    await scheduler_pass(engine)
    assert skipped.trigger_count == 0
    parts.clock.advance(60)
    assert time.strftime("%H:%M %Z", parts.clock.localtime()) == "03:00 CEST"
    await scheduler_pass(engine)
    assert (skipped.trigger_count, after.trigger_count, other.trigger_count) == (1, 1, 0)
    for _ in range(10):
        parts.clock.advance(30)
        await scheduler_pass(engine)
    assert (skipped.trigger_count, after.trigger_count) == (1, 1)


async def test_a_clock_that_was_set_back_a_day_fires_again(timed):
    engine, parts = timed("2026-12-10 18:00:10")
    rule = schedule_rule(engine, "0 18 * * *")
    await scheduler_pass(engine)
    assert rule.trigger_count == 1
    parts.clock.set_wall("2026-12-09 18:00:10")  # someone corrected a wrong date
    await scheduler_pass(engine)
    assert rule.trigger_count == 2


@pytest.mark.parametrize(
    "day_of_week, fires",
    [("thu", True), ("Thursday", True), ("fri", False), ("mon-fri", True), ("sat,sun", False)],
)
async def test_cron_day_of_week_takes_day_names(timed, day_of_week, fires):
    engine, _ = timed("2026-12-10 18:00:10")  # a Thursday
    rule = schedule_rule(engine, f"0 18 * * {day_of_week}")
    await scheduler_pass(engine)
    assert rule.trigger_count == (1 if fires else 0)


# --- the sun: moments and windows tied to sunrise and sunset ------------------------------

# 40 N on the Greenwich meridian, with the clock on UTC. US Naval Observatory
# for 2026-12-21 there: sunrise 07:18, sunset 16:38 (see test_sun.py).
PLACE = (40.0, 0.0)


def sun_rule(engine, at, **fields):
    return engine.create_rule(
        f"at {at}", Trigger(type=TriggerType.SCHEDULE, at=at, **fields), ENABLE
    )


async def test_a_schedule_rule_at_sunset(zone, timed):
    zone("UTC")
    engine, parts = timed("2026-12-21 16:36:10")
    engine.set_location(PLACE)
    at_sunset = sun_rule(engine, "sunset")
    before = sun_rule(engine, "sunset", offset_min=-30)
    after = sun_rule(engine, "sunset", offset_min=15)
    fired = []
    for _ in range(40):  # a pass every 30 s from 16:36 to 16:56
        await scheduler_pass(engine)
        fired.append((at_sunset.trigger_count, after.trigger_count))
        parts.clock.advance(30)
    # 16:36 and 16:37: nothing. 16:38: sunset. 16:53: a quarter of an hour on.
    assert fired[:4] == [(0, 0)] * 4
    assert fired[4:34] == [(1, 0)] * 30
    assert fired[34:] == [(1, 1)] * 6
    assert before.trigger_count == 0  # 16:08 was before the controller started


async def test_a_schedule_rule_at_sunrise_on_its_days_only(zone, timed):
    zone("UTC")
    engine, _ = timed("2026-12-21 07:18:10")  # a Monday
    engine.set_location(PLACE)
    weekdays = sun_rule(engine, "sunrise", days=["mon", "tue"])
    weekend = sun_rule(engine, "sunrise", days=["sat", "sun"])
    await scheduler_pass(engine)
    assert (weekdays.trigger_count, weekend.trigger_count) == (1, 0)


async def test_a_sun_rule_waits_for_a_location(zone, timed):
    zone("UTC")
    engine, parts = timed("2026-12-21 16:38:10")
    rule = sun_rule(engine, "sunset")
    night = Trigger(type=TriggerType.TIME_WINDOW, window=TimeWindow("sunset", "sunrise"))
    porch = engine.create_rule("dark", night, ENABLE)
    await scheduler_pass(engine)
    assert rule.trigger_count == 0 and parts.log == []
    assert engine.rule_status(rule.id) == {"needs_location": True}
    assert engine.rule_status(porch.id)["needs_location"] is True
    assert engine.rule_status(porch.id)["in_window"] is None
    assert state_of(engine, porch) is None
    assert engine.sun_today() is None

    engine.set_location(PLACE)  # takes effect at once, without a restart
    await settle()
    assert state_of(engine, porch) == "on" and parts.log == [("enable_route", ROUTE)]
    assert "needs_location" not in engine.rule_status(porch.id)
    await scheduler_pass(engine)
    assert rule.trigger_count == 1
    assert engine.sun_today() == {"sunrise": "07:18", "sunset": "16:38", "polar": None}

    engine.set_location(None)  # and taking it away stops them, changing nothing
    await scheduler_pass(engine)
    assert state_of(engine, porch) == "on" and engine.rule_status(porch.id)["in_window"] is None


async def test_presence_only_at_night_by_the_sun(zone, timed):
    zone("UTC")
    engine, parts = timed("2026-12-21 16:30:00")  # eight minutes before sunset
    engine.set_location(PLACE)
    trigger = Trigger(TriggerType.INPUT_STATE, DEVICE, 0, EQUALS, True, hold_s=60)
    exit_actions = [Action(type=ActionType.DISABLE_ROUTE, target_id=ROUTE)]
    rule = engine.create_rule(
        "Hall light follows presence at night",
        trigger,
        ENABLE,
        exit_actions=exit_actions,
        during=TimeWindow("sunset", "sunrise"),
    )
    parts.clock.advance(60)  # by day the rule settles to "off"
    await settle()
    parts.log.clear()
    parts.inputs.set(DEVICE, 0, True)  # someone walks in by day: nothing
    await scheduler_pass(engine)
    assert parts.log == [] and state_of(engine, rule) == "off"
    parts.clock.set_wall("2026-12-21 16:38:20")  # and is still there at sunset
    await scheduler_pass(engine)
    assert parts.log == [("enable_route", ROUTE)]
    parts.clock.set_wall("2026-12-22 07:20:00")  # and after sunrise
    await scheduler_pass(engine)
    assert state_of(engine, rule) == "waiting_off"
    parts.clock.advance(60)
    await settle()
    assert parts.log == [("enable_route", ROUTE), ("disable_route", ROUTE)]


async def test_sun_times_follow_the_hosts_time_zone(zone, timed):
    zone("EST5")  # five hours behind UTC, no summer time
    engine, _ = timed("2026-12-21 12:00:00")
    engine.set_location((40.0, -75.0))
    # The same latitude 75 degrees further west: the sun is five hours later
    # by UTC and so at the same local times, within the minute.
    assert engine.sun_today() == {"sunrise": "07:18", "sunset": "16:38", "polar": None}


async def test_no_sun_times_on_a_polar_day(zone, timed):
    zone("UTC")
    engine, _ = timed("2026-06-21 12:00:00")
    engine.set_location((70.0, 20.0))
    assert engine.sun_today() == {"sunrise": None, "sunset": None, "polar": "day"}
    rule = sun_rule(engine, "sunset")
    await scheduler_pass(engine)
    assert rule.trigger_count == 0  # there is no sunset to be at
