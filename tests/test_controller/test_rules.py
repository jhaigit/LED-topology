"""Unit tests for rules dataclasses (Trigger, Action, Rule)."""

import pytest
import yaml

from ltp_controller.rules import (
    Action,
    ActionType,
    ComparisonOp,
    Rule,
    TimeWindow,
    Trigger,
    TriggerType,
)


class TestTriggerType:
    def test_values(self):
        assert TriggerType.INPUT_CHANGE == "input_change"
        assert TriggerType.INPUT_STATE == "input_state"
        assert TriggerType.SCHEDULE == "schedule"


class TestActionType:
    def test_values(self):
        assert ActionType.SET_CONTROL == "set_control"
        assert ActionType.FILL_SOLID == "fill_solid"
        assert ActionType.CLEAR == "clear"
        assert ActionType.START_SEQUENCE == "start_sequence"
        assert ActionType.STOP_SEQUENCE == "stop_sequence"
        assert ActionType.ENABLE_ROUTE == "enable_route"
        assert ActionType.DISABLE_ROUTE == "disable_route"


class TestComparisonOp:
    def test_values(self):
        assert ComparisonOp.EQUALS == "eq"
        assert ComparisonOp.NOT_EQUALS == "ne"
        assert ComparisonOp.CHANGED_TO == "changed_to"
        assert ComparisonOp.CHANGED_FROM == "changed_from"


class TestTrigger:
    def test_input_change_to_dict(self):
        trigger = Trigger(
            type=TriggerType.INPUT_CHANGE,
            sink_id="sink-123",
            input_id=0,
            comparison=ComparisonOp.CHANGED_TO,
            value=True,
        )
        d = trigger.to_dict()
        assert d["type"] == "input_change"
        assert d["sink_id"] == "sink-123"
        assert d["input_id"] == 0
        assert d["comparison"] == "changed_to"
        assert d["value"] is True

    def test_input_state_to_dict(self):
        trigger = Trigger(
            type=TriggerType.INPUT_STATE,
            sink_id="sink-456",
            input_id=2,
            comparison=ComparisonOp.EQUALS,
            value=5,
        )
        d = trigger.to_dict()
        assert d["type"] == "input_state"
        assert d["comparison"] == "eq"
        assert d["value"] == 5

    def test_schedule_to_dict(self):
        trigger = Trigger(
            type=TriggerType.SCHEDULE,
            cron="0 8 * * *",
            jitter_minutes=5.0,
            days=["mon", "tue", "wed"],
        )
        d = trigger.to_dict()
        assert d["type"] == "schedule"
        assert d["cron"] == "0 8 * * *"
        assert d["jitter_minutes"] == 5.0
        assert d["days"] == ["mon", "tue", "wed"]

    def test_schedule_no_jitter_no_days(self):
        trigger = Trigger(
            type=TriggerType.SCHEDULE,
            cron="*/5 * * * *",
        )
        d = trigger.to_dict()
        assert "jitter_minutes" not in d
        assert "days" not in d

    def test_from_dict_input(self):
        data = {
            "type": "input_change",
            "sink_id": "abc",
            "input_id": 1,
            "comparison": "changed_from",
            "value": False,
        }
        trigger = Trigger.from_dict(data)
        assert trigger.type == TriggerType.INPUT_CHANGE
        assert trigger.sink_id == "abc"
        assert trigger.input_id == 1
        assert trigger.comparison == ComparisonOp.CHANGED_FROM
        assert trigger.value is False

    def test_from_dict_schedule(self):
        data = {
            "type": "schedule",
            "cron": "30 22 * * *",
            "jitter_minutes": 2.0,
            "days": ["fri", "sat"],
        }
        trigger = Trigger.from_dict(data)
        assert trigger.type == TriggerType.SCHEDULE
        assert trigger.cron == "30 22 * * *"
        assert trigger.jitter_minutes == 2.0
        assert trigger.days == ["fri", "sat"]

    def test_roundtrip(self):
        trigger = Trigger(
            type=TriggerType.INPUT_CHANGE,
            sink_id="s1",
            input_id=3,
            comparison=ComparisonOp.NOT_EQUALS,
            value=10,
        )
        restored = Trigger.from_dict(trigger.to_dict())
        assert restored.type == trigger.type
        assert restored.sink_id == trigger.sink_id
        assert restored.input_id == trigger.input_id
        assert restored.comparison == trigger.comparison
        assert restored.value == trigger.value


class TestAction:
    def test_set_control_to_dict(self):
        action = Action(
            type=ActionType.SET_CONTROL,
            target_id="sink-1",
            control_id="brightness",
            value=200,
        )
        d = action.to_dict()
        assert d["type"] == "set_control"
        assert d["target_id"] == "sink-1"
        assert d["control_id"] == "brightness"
        assert d["value"] == 200

    def test_fill_solid_to_dict(self):
        action = Action(
            type=ActionType.FILL_SOLID,
            target_id="sink-2",
            value="#FF0000",
        )
        d = action.to_dict()
        assert d["type"] == "fill_solid"
        assert d["value"] == "#FF0000"

    def test_clear_to_dict(self):
        action = Action(type=ActionType.CLEAR, target_id="sink-3")
        d = action.to_dict()
        assert d["type"] == "clear"
        assert d["target_id"] == "sink-3"

    def test_from_dict(self):
        data = {
            "type": "start_sequence",
            "target_id": "seq-abc",
        }
        action = Action.from_dict(data)
        assert action.type == ActionType.START_SEQUENCE
        assert action.target_id == "seq-abc"

    def test_roundtrip(self):
        action = Action(
            type=ActionType.SET_CONTROL,
            target_id="sink-1",
            control_id="gamma",
            value=2.2,
        )
        restored = Action.from_dict(action.to_dict())
        assert restored.type == action.type
        assert restored.target_id == action.target_id
        assert restored.control_id == action.control_id
        assert restored.value == action.value


class TestRule:
    def test_create(self):
        trigger = Trigger(type=TriggerType.INPUT_CHANGE, sink_id="s1", input_id=0)
        actions = [Action(type=ActionType.FILL_SOLID, target_id="s1", value="#00FF00")]
        rule = Rule.create("My Rule", trigger, actions)

        assert rule.name == "My Rule"
        assert rule.enabled is True
        assert rule.trigger == trigger
        assert rule.actions == actions
        assert rule.id  # non-empty

    def test_create_disabled(self):
        trigger = Trigger(type=TriggerType.SCHEDULE, cron="0 * * * *")
        rule = Rule.create("Disabled Rule", trigger, [], enabled=False)
        assert rule.enabled is False

    def test_to_dict(self):
        trigger = Trigger(type=TriggerType.INPUT_CHANGE, sink_id="s1", input_id=0)
        actions = [Action(type=ActionType.CLEAR, target_id="s1")]
        rule = Rule(
            id="rule-1",
            name="Test Rule",
            enabled=True,
            trigger=trigger,
            actions=actions,
            trigger_count=5,
        )
        d = rule.to_dict()
        assert d["id"] == "rule-1"
        assert d["name"] == "Test Rule"
        assert d["enabled"] is True
        assert d["trigger"]["type"] == "input_change"
        assert len(d["actions"]) == 1
        assert d["trigger_count"] == 5

    def test_from_dict(self):
        data = {
            "id": "rule-2",
            "name": "Rule Two",
            "enabled": False,
            "trigger": {
                "type": "schedule",
                "cron": "0 9 * * *",
            },
            "actions": [
                {"type": "start_sequence", "target_id": "seq-1"},
            ],
        }
        rule = Rule.from_dict(data)
        assert rule.id == "rule-2"
        assert rule.name == "Rule Two"
        assert rule.enabled is False
        assert rule.trigger.type == TriggerType.SCHEDULE
        assert rule.trigger.cron == "0 9 * * *"
        assert len(rule.actions) == 1
        assert rule.actions[0].type == ActionType.START_SEQUENCE

    def test_roundtrip(self):
        trigger = Trigger(
            type=TriggerType.SCHEDULE,
            cron="*/10 * * * *",
            jitter_minutes=1.0,
            days=["mon"],
        )
        actions = [
            Action(type=ActionType.FILL_SOLID, target_id="s1", value="#FFFFFF"),
            Action(type=ActionType.SET_CONTROL, target_id="s2", control_id="brightness", value=100),
        ]
        rule = Rule.create("Roundtrip", trigger, actions)
        restored = Rule.from_dict(rule.to_dict())

        assert restored.id == rule.id
        assert restored.name == rule.name
        assert restored.trigger.cron == "*/10 * * * *"
        assert len(restored.actions) == 2


# --- what was added for state, timing and time windows ---------------------------------

# Rule dicts as controller.yaml holds them today, one per trigger type.
TODAYS_RULES = [
    {
        "id": "r-edge",
        "name": "Button starts the show",
        "enabled": True,
        "trigger": {
            "type": "input_change",
            "sink_id": "ring",
            "input_id": 2,
            "comparison": "changed_to",
            "value": True,
        },
        "actions": [{"type": "start_sequence", "target_id": "show"}],
        "last_triggered": 1765000000.5,
        "trigger_count": 7,
    },
    {
        "id": "r-level",
        "name": "Zone near",
        "enabled": False,
        "trigger": {
            "type": "input_state",
            "sink_id": "radar",
            "input_id": 1,
            "comparison": "eq",
            "value": "near",
        },
        "actions": [
            {"type": "set_control", "target_id": "strip", "control_id": "brightness", "value": 200}
        ],
        "last_triggered": None,
        "trigger_count": 0,
    },
    {
        "id": "r-cron",
        "name": "Evening",
        "enabled": True,
        "trigger": {
            "type": "schedule",
            "cron": "0 18 * * *",
            "jitter_minutes": 5.0,
            "days": ["mon", "fri"],
        },
        "actions": [{"type": "enable_route", "target_id": "porch"}],
        "last_triggered": None,
        "trigger_count": 0,
    },
]


@pytest.mark.parametrize("saved", TODAYS_RULES, ids=lambda rule: rule["id"])
def test_a_rule_from_todays_config_loads_and_saves_unchanged(saved):
    rule = Rule.from_dict(saved)
    rule.validate()  # nothing that loaded before is refused now
    assert rule.to_dict() == saved
    assert list(rule.to_dict()) == list(saved)  # and the keys keep their order


def test_the_new_comparisons_and_trigger_type_have_their_values():
    assert ComparisonOp.GREATER_THAN == "gt"
    assert ComparisonOp.AT_LEAST == "ge"
    assert ComparisonOp.LESS_THAN == "lt"
    assert ComparisonOp.AT_MOST == "le"
    assert TriggerType.TIME_WINDOW == "time_window"


NEW_RULES = [
    {  # the presence light of the plan
        "name": "Hall light follows presence at night",
        "trigger": {
            "type": "input_state",
            "sink_id": "radar",
            "input_id": 0,
            "comparison": "eq",
            "value": True,
            "for_s": 1,
            "hold_s": 300,
            "stale_s": 60,
        },
        "actions": [{"type": "enable_route", "target_id": "hall"}],
        "exit_actions": [{"type": "disable_route", "target_id": "hall"}],
        "during": {"from": "sunset", "to": "sunrise"},
    },
    {  # hysteresis
        "name": "Evening light",
        "trigger": {
            "type": "input_state",
            "sink_id": "sink",
            "input_id": 1,
            "comparison": "lt",
            "value": 20,
            "release": 30,
        },
        "actions": [{"type": "enable_route", "target_id": "porch"}],
        "exit_actions": [{"type": "disable_route", "target_id": "porch"}],
    },
    {  # cooldown, limited to weekday nights
        "name": "Touch flashes, at most every 10 s",
        "trigger": {
            "type": "input_change",
            "sink_id": "ring",
            "input_id": 2,
            "comparison": "gt",
            "value": 100,
            "cooldown_s": 10.5,
        },
        "actions": [{"type": "start_sequence", "target_id": "flash"}],
        "during": {"from": "22:00", "to": "06:00", "days": ["mon", "tue", "wed", "thu", "fri"]},
    },
    {  # a span of time as one rule
        "name": "Porch light in the evening",
        "trigger": {
            "type": "time_window",
            "from": "sunset",
            "to": "23:30",
            "from_offset_min": -20,
        },
        "actions": [{"type": "enable_route", "target_id": "porch"}],
        "exit_actions": [{"type": "disable_route", "target_id": "porch"}],
    },
    {  # a moment tied to the sun
        "name": "Blinds sequence at sunrise",
        "trigger": {"type": "schedule", "at": "sunrise", "offset_min": 15, "days": ["sat", "sun"]},
        "actions": [{"type": "start_sequence", "target_id": "morning"}],
    },
]


@pytest.mark.parametrize("written", NEW_RULES, ids=lambda rule: rule["name"])
def test_every_new_field_round_trips(written):
    rule = Rule.from_dict({"id": "r1", **written})
    rule.validate()
    saved = rule.to_dict()
    for key in ("trigger", "actions", "exit_actions", "during"):
        assert saved.get(key) == written.get(key)
    assert Rule.from_dict(saved) == rule
    # ...and through YAML, where an unquoted clock time would come back a number.
    assert Rule.from_dict(yaml.safe_load(yaml.dump(saved))) == rule


def test_a_number_keeps_the_type_it_was_written_with():
    data = dict(NEW_RULES[0]["trigger"], for_s=1, hold_s=2.5)
    saved = Trigger.from_dict(data).to_dict()
    assert (saved["for_s"], type(saved["for_s"])) == (1, int)
    assert (saved["hold_s"], type(saved["hold_s"])) == (2.5, float)
    assert Trigger.from_dict(dict(data, for_s="1.5")).for_s == 1.5  # text from a form


def test_what_a_rule_needs_and_is():
    presence, band, touch, porch, blinds = (
        Rule.from_dict({"id": "r", **rule}) for rule in NEW_RULES
    )
    assert [r.is_level for r in (presence, band, touch, porch, blinds)] == [
        True,
        True,
        False,
        True,
        False,
    ]
    assert [r.needs_sun() for r in (presence, band, touch, porch, blinds)] == [
        True,
        False,
        False,
        True,
        True,
    ]
    assert presence.windows() == [TimeWindow("sunset", "sunrise")]
    assert band.windows() == []
    assert porch.windows() == [porch.trigger.window]


def level_trigger(**fields):
    base = {"type": "input_state", "sink_id": "s", "input_id": 0, "comparison": "gt", "value": 30}
    return Trigger.from_dict({**base, **fields})


def edge_trigger(**fields):
    base = {"type": "input_change", "sink_id": "s", "input_id": 0, "comparison": "eq", "value": 1}
    return Trigger.from_dict({**base, **fields})


REFUSED_TRIGGERS = [
    (level_trigger(release=31), "at or below"),  # gt lets go below its value, not above
    (level_trigger(comparison="ge", release=30.5), "at or below"),
    (level_trigger(comparison="lt", release=29), "at or above"),
    (level_trigger(comparison="le", release=29.9), "at or above"),
    (level_trigger(comparison="eq", release=5), "gt, ge, lt or le"),
    (level_trigger(release=True), "release must be a number"),
    (level_trigger(value="far"), "needs a number"),
    (level_trigger(value=True), "needs a number"),
    (level_trigger(for_s=-1), "for_s must be"),
    (level_trigger(hold_s=float("inf")), "hold_s must be"),
    (level_trigger(stale_s=-5), "stale_s must be"),
    (level_trigger(cooldown_s=10), "input_change trigger only"),
    (edge_trigger(cooldown_s=-1), "cooldown_s must be"),
    (edge_trigger(for_s=1), "input_state trigger only"),
    (edge_trigger(hold_s=1), "input_state trigger only"),
    (edge_trigger(comparison="gt", value=30, release=20), "input_state trigger only"),
    (edge_trigger(stale_s=30), "input_state trigger only"),
    (Trigger.from_dict({"type": "schedule", "at": "noon"}), "sunrise or sunset"),
    (Trigger.from_dict({"type": "schedule", "at": "sunset", "cron": "0 18 * * *"}), "not both"),
    (Trigger.from_dict({"type": "schedule", "cron": "0 18 * * *", "offset_min": 5}), "applies to"),
    (Trigger.from_dict({"type": "schedule", "at": "sunset", "offset_min": 900}), "between"),
    (Trigger(type=TriggerType.TIME_WINDOW), "needs 'from' and 'to'"),
    (Trigger.from_dict({"type": "time_window", "from": "22:00", "to": "22:00"}), "the same"),
]


@pytest.mark.parametrize("trigger, words", REFUSED_TRIGGERS)
def test_trigger_validate_refuses(trigger, words):
    with pytest.raises(ValueError, match=words):
        trigger.validate()


def test_trigger_validate_accepts_the_edges():
    level_trigger(release=30).validate()  # release equal to the value: no band, allowed
    level_trigger(comparison="lt", release=30).validate()
    level_trigger(for_s=0, hold_s=0).validate()
    edge_trigger(comparison="gt", value=100, cooldown_s=10).validate()
    Trigger.from_dict({"type": "schedule", "cron": ""}).validate()  # as today: it never fires
    Trigger.from_dict({"type": "schedule", "at": "sunset", "offset_min": -720}).validate()


def rule_with(trigger: Trigger, **fields) -> Rule:
    return Rule.create("r", trigger, [Action(ActionType.ENABLE_ROUTE, "a")], **fields)


EXIT = [Action(ActionType.DISABLE_ROUTE, "a")]
NIGHT = TimeWindow("22:00", "06:00")
CRON = Trigger(type=TriggerType.SCHEDULE, cron="0 18 * * *")
EVENING = Trigger(type=TriggerType.TIME_WINDOW, window=TimeWindow("18:00", "23:30"))


def test_rule_validate_refuses_fields_on_the_wrong_kind_of_rule():
    with pytest.raises(ValueError, match="exit_actions apply"):
        rule_with(edge_trigger(), exit_actions=EXIT).validate()
    with pytest.raises(ValueError, match="exit_actions apply"):
        rule_with(CRON, exit_actions=EXIT).validate()
    with pytest.raises(ValueError, match="'during' applies"):
        rule_with(CRON, during=NIGHT).validate()
    with pytest.raises(ValueError, match="'during' applies"):
        rule_with(EVENING, during=NIGHT).validate()
    with pytest.raises(ValueError, match="the same"):
        rule_with(edge_trigger(), during=TimeWindow("22:00", "22:00")).validate()
    with pytest.raises(ValueError, match="at or below"):
        rule_with(level_trigger(release=40)).validate()  # the trigger is checked too


def test_rule_validate_accepts_each_kind_with_what_belongs_to_it():
    rule_with(level_trigger(), exit_actions=EXIT, during=NIGHT).validate()
    rule_with(edge_trigger(), during=NIGHT).validate()
    rule_with(EVENING, exit_actions=EXIT).validate()
    rule_with(CRON).validate()


def test_a_field_on_the_wrong_trigger_type_is_still_written():
    # validate() refuses it; a save must not quietly make the rule valid.
    assert edge_trigger(for_s=3).to_dict()["for_s"] == 3
    assert level_trigger(cooldown_s=4).to_dict()["cooldown_s"] == 4
