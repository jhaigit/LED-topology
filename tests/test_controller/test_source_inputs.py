"""Sources have inputs too: a source declares them, the controller hears them,
rules fire on them, the web UI lists them.

Real pieces throughout: ltp_source.Source on loopback (mDNS kept off the
network), the controller's Controller, InputEventManager and RuleEngine, and
the Flask app. Only discovery is handed in by hand, as in
test_route_source_restart.py.
"""

import asyncio
import threading
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest

import ltp_source.source as source_module
from libltp import DiscoveredDevice, MessageType, capability_request
from libltp.transport import ControlClient
from libltp.types import SERVICE_TYPE_SOURCE
from ltp_controller.controller import Controller
from ltp_controller.input_manager import InputEventManager
from ltp_controller.rule_engine import RuleEngine
from ltp_controller.rules import Action, ActionType, ComparisonOp, Trigger, TriggerType
from ltp_source.patterns.base import Pattern, PatternRegistry
from ltp_source.source import Source, SourceConfig

HOST = "127.0.0.1"


@PatternRegistry.register
class InputTestPattern(Pattern):
    """Draws nothing; has a switch and a text input, set from outside."""

    name = "input-test"

    def __init__(self, params=None):
        super().__init__(params)
        self.initial = (params or {}).get("initial", False)
        self.set_input = None

    def render(self, buffer: np.ndarray) -> None:
        buffer[:] = 0

    def get_inputs(self) -> list[dict[str, Any]]:
        return [
            {"name": "presence", "type": "motion", "value": self.initial},
            {"name": "zone", "type": "zone", "value": "none"},
        ]

    def attach_inputs(self, set_input) -> None:
        self.set_input = set_input


@PatternRegistry.register
class NoInputPattern(Pattern):
    name = "no-input-test"

    def render(self, buffer: np.ndarray) -> None:
        buffer[:] = 0


class _Quiet:
    """Stands in for mDNS advertiser and browser."""

    def __init__(self, *a, **k):
        self.sinks = []

    async def start(self):
        pass

    async def stop(self):
        pass


@pytest.fixture(autouse=True)
def no_mdns(monkeypatch):
    monkeypatch.setattr(source_module, "SourceAdvertiser", _Quiet)
    monkeypatch.setattr(source_module, "ServiceBrowser", _Quiet)


async def start_source(pattern="input-test", **params) -> Source:
    source = Source(SourceConfig(name="test", dimensions=[4], pattern=pattern, pattern_params=params))
    await source.start()
    return source


def discover(controller: Controller, port: int, name="radar", device_id=None) -> str:
    device_id = device_id or uuid.uuid4()
    controller._on_device_discovered(
        DiscoveredDevice(
            name=name, service_type=SERVICE_TYPE_SOURCE, host=HOST, port=port,
            device_id=device_id, display_name=name, description="",
            properties={"dim": "4"}, addresses=[HOST],
        ),
        True,
    )
    return str(device_id)


async def until(condition, what, timeout=5.0):
    try:
        async with asyncio.timeout(timeout):
            while not condition():
                await asyncio.sleep(0.02)
    except TimeoutError:
        raise AssertionError(f"never happened: {what}") from None


# --- the source end ----------------------------------------------------------


async def test_source_declares_inputs_and_sends_changes():
    source = await start_source()
    events = []
    client = ControlClient(HOST, source.control_port, handler=events.append)
    await client.connect()
    try:
        cap = await client.request(capability_request(1))
        assert cap.data["device"]["inputs"] == [
            {"id": 0, "name": "presence", "type": "motion", "value": False},
            {"id": 1, "name": "zone", "type": "zone", "value": "none"},
        ]

        # From another thread, as a radar's reader thread does.
        pattern = source._pattern
        t = threading.Thread(target=pattern.set_input, args=(0, True))
        t.start()
        t.join()
        pattern.set_input(1, "near")
        pattern.set_input(1, "near")  # unchanged: not sent again
        await until(lambda: len(events) >= 2, "two input events")
        await asyncio.sleep(0.1)

        assert [e.type for e in events] == [MessageType.INPUT_EVENT] * 2
        assert [(e.data["input_id"], e.data["value"]) for e in events] == [(0, True), (1, "near")]
        assert events[1].data["input_name"] == "zone"
        cap = await client.request(capability_request(2))
        assert [i["value"] for i in cap.data["device"]["inputs"]] == [True, "near"]
    finally:
        await client.close()
        await source.stop()


async def test_source_without_inputs_declares_none():
    source = await start_source("no-input-test")
    client = ControlClient(HOST, source.control_port)
    await client.connect()
    try:
        cap = await client.request(capability_request(1))
        assert "inputs" not in cap.data["device"]
    finally:
        await client.close()
        await source.stop()


# --- the controller end ------------------------------------------------------


@pytest.fixture
async def controller_rig():
    controller = Controller()
    inputs = InputEventManager(controller, None)
    heard = []
    inputs.add_listener(lambda *event: heard.append(event))
    await inputs.start()
    try:
        yield controller, inputs, heard
    finally:
        await inputs.stop()


async def test_controller_hears_a_sources_inputs(controller_rig):
    controller, inputs, heard = controller_rig
    source = await start_source()
    try:
        source_id = discover(controller, source.control_port)
        await until(lambda: len(inputs.get_inputs_for_device(source_id)) == 2, "inputs loaded")
        assert inputs.is_connected(source_id)
        assert heard == []  # loading the first values is not an event

        source._pattern.set_input(0, True)
        await until(lambda: heard, "an input event")
        assert heard[0] == (source_id, 0, "presence", "motion", False, True)
        assert inputs.get_input_state(source_id, 0).value is True
    finally:
        await source.stop()


async def test_controller_leaves_sources_without_inputs_alone(controller_rig):
    controller, inputs, _ = controller_rig
    source = await start_source("no-input-test")
    try:
        source_id = discover(controller, source.control_port)
        await until(lambda: inputs._source_has_inputs.get(source_id) is False, "probed")
        assert not inputs.is_connected(source_id)
        assert inputs.get_inputs_for_device(source_id) == []
        await until(lambda: len(source._control_server.connections) == 0, "probe closed")
    finally:
        await source.stop()


async def test_source_restart_reconnects_and_reports_a_missed_change(controller_rig):
    controller, inputs, heard = controller_rig
    device_id = uuid.uuid4()
    first = await start_source(initial=True)
    source_id = discover(controller, first.control_port, device_id=device_id)
    await until(lambda: inputs.is_connected(source_id), "connected")
    assert inputs.get_input_state(source_id, 0).value is True
    await first.stop()

    # The source comes back (new port, as after a restart) with nobody there.
    second = await start_source(initial=False)
    try:
        discover(controller, second.control_port, device_id=device_id)
        await until(lambda: heard, "the change while it was away")
        assert heard[0] == (source_id, 0, "presence", "motion", True, False)
        assert inputs.is_connected(source_id)

        second._pattern.set_input(1, "far")
        await until(lambda: len(heard) == 2, "events on the new connection")
        assert heard[1][1:] == (1, "zone", "zone", "none", "far")
    finally:
        await second.stop()


async def test_rule_fires_on_a_source_input(controller_rig):
    controller, inputs, _ = controller_rig
    router = MagicMock()
    router.enable_route = AsyncMock(return_value=True)
    engine = RuleEngine(controller, router, None, inputs)
    engine.set_event_loop(asyncio.get_running_loop())
    engine.start()
    source = await start_source()
    try:
        source_id = discover(controller, source.control_port)
        rule = engine.create_rule(
            "someone near",
            Trigger(
                type=TriggerType.INPUT_CHANGE, sink_id=source_id, input_id=1,
                comparison=ComparisonOp.CHANGED_TO, value="near",
            ),
            [Action(type=ActionType.ENABLE_ROUTE, target_id="hall-route")],
        )
        await until(lambda: inputs.is_connected(source_id), "connected")

        source._pattern.set_input(1, "middle")
        source._pattern.set_input(1, "near")
        await until(lambda: router.enable_route.await_count == 1, "the route enabled")
        router.enable_route.assert_awaited_with("hall-route")
        assert rule.trigger_count == 1
    finally:
        engine.stop()
        await source.stop()


# --- level rules, end to end ---------------------------------------------------

# Seconds a level rule in these tests stays on after presence ends: long
# enough to see the route still enabled, short enough not to slow the suite.
SHORT_HOLD_S = 0.3


def presence_light(engine: RuleEngine, source_id: str, hold_s: float = SHORT_HOLD_S):
    return engine.create_rule(
        "Hall light follows presence",
        Trigger(
            type=TriggerType.INPUT_STATE, sink_id=source_id, input_id=0,
            comparison=ComparisonOp.EQUALS, value=True, hold_s=hold_s,
        ),
        [Action(type=ActionType.ENABLE_ROUTE, target_id="hall-route")],
        exit_actions=[Action(type=ActionType.DISABLE_ROUTE, target_id="hall-route")],
    )


@pytest.fixture
async def engine_rig(controller_rig):
    controller, inputs, _ = controller_rig
    log = []

    async def enable_route(route_id):
        log.append(("enable", route_id))
        return True

    async def disable_route(route_id):
        log.append(("disable", route_id))
        return True

    router = MagicMock()
    router.enable_route = AsyncMock(side_effect=enable_route)
    router.disable_route = AsyncMock(side_effect=disable_route)
    engine = RuleEngine(controller, router, None, inputs)
    engine.set_event_loop(asyncio.get_running_loop())
    engine.start()
    try:
        yield controller, inputs, engine, log
    finally:
        engine.stop()


async def test_a_level_rule_enables_a_route_and_disables_it_after_its_hold(engine_rig):
    controller, inputs, engine, log = engine_rig
    source = await start_source()
    try:
        source_id = discover(controller, source.control_port)
        rule = presence_light(engine, source_id)
        await until(lambda: inputs.is_connected(source_id), "connected")
        # Nobody there when the rule first hears of it: after the hold it is
        # brought to "off".
        await until(lambda: log == [("disable", "hall-route")], "the first value settled")
        assert engine.rule_status(rule.id)["state"] == "off"

        loop = asyncio.get_running_loop()
        source._pattern.set_input(0, True)
        await until(lambda: len(log) == 2, "the route enabled")
        source._pattern.set_input(0, False)
        left_at = loop.time()
        await until(lambda: engine.rule_status(rule.id)["state"] == "waiting_off", "the hold")
        assert 0 < engine.rule_status(rule.id)["seconds_left"] <= SHORT_HOLD_S
        await until(lambda: len(log) == 3, "the route disabled")
        assert loop.time() - left_at >= SHORT_HOLD_S * 0.9  # not before the hold was over
        assert log[1:] == [("enable", "hall-route"), ("disable", "hall-route")]
        assert rule.trigger_count == 1
    finally:
        await source.stop()


async def test_a_return_during_the_hold_keeps_the_route_enabled(engine_rig):
    controller, _inputs, engine, log = engine_rig
    source = await start_source(initial=True)
    try:
        source_id = discover(controller, source.control_port)
        rule = presence_light(engine, source_id, hold_s=0.5)
        # Someone is there when the source is first heard: on, from its first value.
        await until(lambda: log == [("enable", "hall-route")], "on from the first value")
        source._pattern.set_input(0, False)
        await until(lambda: engine.rule_status(rule.id)["state"] == "waiting_off", "the hold")
        source._pattern.set_input(0, True)
        await until(lambda: engine.rule_status(rule.id)["state"] == "on", "back on")
        await asyncio.sleep(0.7)  # past where the hold would have ended
        assert log == [("enable", "hall-route")]
    finally:
        await source.stop()


async def test_a_level_rule_created_after_the_source_connected_gets_its_first_value(engine_rig):
    controller, inputs, engine, log = engine_rig
    source = await start_source(initial=True)
    try:
        source_id = discover(controller, source.control_port)
        await until(lambda: inputs.is_connected(source_id), "connected")
        assert log == []
        rule = presence_light(engine, source_id)  # no event will come: presence stays true
        await until(lambda: log == [("enable", "hall-route")], "the route enabled")
        assert engine.rule_status(rule.id)["state"] == "on"
    finally:
        await source.stop()


async def test_load_listeners_hear_every_value_read_including_the_first(controller_rig):
    controller, inputs, heard = controller_rig
    loaded = []
    inputs.add_load_listener(lambda *value: loaded.append(value))
    source = await start_source(initial=True)
    try:
        source_id = discover(controller, source.control_port)
        await until(lambda: len(loaded) == 2, "both inputs read")
        assert loaded == [(source_id, 0, True), (source_id, 1, "none")]
        assert heard == []  # a value that is read is not an input event
    finally:
        await source.stop()


# --- unreachable devices -------------------------------------------------------

# Seconds a rule in these tests waits before it counts a silent device as
# gone, and seconds between the input manager's looks at its connections
# (5 s in service): both short, so that the tests take about a second.
SHORT_STALE_S = 0.3
FAST_RETRY_S = 0.05


@pytest.fixture
def fast_retry(monkeypatch):
    """Ask for it before the rig: the retry loop reads the time at each pass."""
    monkeypatch.setattr("ltp_controller.input_manager.SOURCE_RETRY_S", FAST_RETRY_S)


async def test_connection_listeners_hear_a_source_come_go_and_come_back(
    fast_retry, controller_rig
):
    controller, inputs, _ = controller_rig
    told = []  # (connected, the value of input 0 on record when it was said)

    def listener(device_id, connected):
        told.append((connected, inputs.get_input_state(device_id, 0).value))

    inputs.add_connection_listener(listener)
    device_id = uuid.uuid4()
    first = await start_source(initial=True)
    source_id = discover(controller, first.control_port, device_id=device_id)
    await until(lambda: told == [(True, True)], "the first connection reported")
    await first.stop()
    await until(lambda: len(told) == 2, "the drop reported")
    assert told[1] == (False, True)  # the last value heard stays on record

    # Back (new port, as after a restart) with nobody there: the value read
    # on the new connection is in place before the connection is reported.
    second = await start_source(initial=False)
    try:
        discover(controller, second.control_port, device_id=device_id)
        await until(lambda: len(told) == 3, "the return reported")
        assert told[2] == (True, False)
        assert inputs.is_connected(source_id)

        inputs.remove_connection_listener(listener)
    finally:
        await second.stop()
    await until(lambda: not inputs.is_connected(source_id), "the second drop")
    await asyncio.sleep(4 * FAST_RETRY_S)
    assert len(told) == 3  # a removed listener hears no more


async def test_stopping_a_source_turns_a_level_rule_off_after_stale_s_and_hold_s(
    fast_retry, engine_rig
):
    controller, inputs, engine, log = engine_rig
    loop = asyncio.get_running_loop()
    source = await start_source()
    try:
        source_id = discover(controller, source.control_port)
        rule = engine.create_rule(
            "Hall light follows presence",
            Trigger(
                type=TriggerType.INPUT_STATE, sink_id=source_id, input_id=0,
                comparison=ComparisonOp.EQUALS, value=True,
                hold_s=SHORT_HOLD_S, stale_s=SHORT_STALE_S,
            ),
            [Action(type=ActionType.ENABLE_ROUTE, target_id="hall-route")],
            exit_actions=[Action(type=ActionType.DISABLE_ROUTE, target_id="hall-route")],
        )
        await until(lambda: inputs.is_connected(source_id), "connected")
        source._pattern.set_input(0, True)
        await until(lambda: engine.rule_status(rule.id)["state"] == "on", "the rule on")
        log.clear()
    finally:
        await source.stop()  # the power cut, with someone in the room
    stopped_at = loop.time()

    await until(lambda: log == [("disable", "hall-route")], "the route disabled")
    assert loop.time() - stopped_at >= (SHORT_STALE_S + SHORT_HOLD_S) * 0.9
    status = engine.rule_status(rule.id)
    assert status["state"] == "off" and status["unreachable"] is True
    assert inputs.get_input_state(source_id, 0).value is True  # the last value heard


# --- the web UI --------------------------------------------------------------


def _web_client(inputs: InputEventManager, rules=(), sinks=()):
    from ltp_controller.keystore import KeyStore
    from ltp_controller.security import AuthManager, WebSecuritySettings, hash_password
    from ltp_controller.web.app import create_app

    source = SimpleNamespace(
        id="src-1", name="Hall Radar", description="", host=HOST, port=1, online=True,
        device=SimpleNamespace(host=HOST, properties={}), capabilities=None,
        controls=[], control_values={}, to_dict=lambda: {"id": "src-1", "name": "Hall Radar"},
    )
    controller = MagicMock()
    controller.sinks = list(sinks)
    controller.sources = [source]
    controller.sink_group_manager.groups = []
    controller.fleets = []
    controller.get_sink = lambda i: None
    controller.get_source = lambda i: source if i == "src-1" else None
    controller._connection_pool = None
    settings = WebSecuritySettings(
        auth=AuthManager.from_config(
            {"users": [{"name": "admin", "role": "admin", "password_hash": hash_password("pw")}]}
        ), secret_key=b"t" * 32,
        secure_cookies=False, public_read=True,
    )
    # A real engine, not started: it holds the rules and answers for them.
    rule_engine = RuleEngine(controller, MagicMock(routes=[]), None, inputs)
    rule_engine.load_from_config([rule.to_dict() for rule in rules])
    app = create_app(
        controller=controller, router=MagicMock(routes=[]), web_security=settings,
        keystore=KeyStore(), input_manager=inputs, rule_engine=rule_engine,
    )
    client = app.test_client()
    client.rule_engine = rule_engine
    return client


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr("ltp_controller.security.PBKDF2_ITERATIONS", 1000)


def test_web_lists_source_inputs():
    inputs = InputEventManager(MagicMock(), None)
    inputs._load_input_states(
        "src-1",
        [{"id": 0, "name": "presence", "type": "motion", "value": True},
         {"id": 1, "name": "zone", "type": "zone", "value": "near"}],
    )
    client = _web_client(inputs)

    r = client.get("/api/devices/src-1/inputs")
    assert r.status_code == 200
    data = r.get_json()
    assert data["device_kind"] == "source" and data["device_name"] == "Hall Radar"
    assert [(i["name"], i["value"]) for i in data["inputs"]] == [("presence", True), ("zone", "near")]

    assert client.get("/api/devices/nope/inputs").status_code == 404

    all_inputs = client.get("/api/inputs").get_json()
    assert all_inputs["src-1"]["device_kind"] == "source"
    assert all_inputs["src-1"]["sink_name"] == "Hall Radar"  # old field kept

    page = client.get("/rules").get_data(as_text=True)
    assert '<optgroup label="Sources">' in page
    assert '<option value="src-1">Hall Radar</option>' in page

    page = client.get("/sources").get_data(as_text=True)
    assert 'id="inputs-src-1"' in page and "js/device-inputs.js" in page


def test_rules_are_shown_in_words():
    """As the owner's 2026-12-08 rule read: "When: Input 0 on LD2410C Radar
    equals True / Then: Fill d6f5554a-... with" (an id, and no colour text)."""
    from ltp_controller.rules import Rule

    inputs = InputEventManager(MagicMock(), None)
    inputs._load_input_states("src-1", [{"id": 0, "name": "presence", "type": "motion"}])
    sink = SimpleNamespace(id="d6f5554a", name="Office Light")
    rules = [
        Rule.create(
            "OfficeLight",
            Trigger(type=TriggerType.INPUT_CHANGE, sink_id="src-1", input_id=0,
                    comparison=ComparisonOp.EQUALS, value=True),
            [
                Action(type=ActionType.FILL_SOLID, target_id="d6f5554a", value={"color": "#ffaa00"}),
                Action(type=ActionType.FILL_SOLID, target_id="gone-sink", value=[0, 128, 255]),
                Action(type=ActionType.FILL_SOLID, target_id="d6f5554a", value="#102030"),
            ],
        )
    ]
    page = _web_client(inputs, rules, [sink]).get("/rules").get_data(as_text=True)
    text = " ".join(page.split())
    assert "<strong>presence</strong> (input 0) on <strong>Hall Radar</strong>" in text
    assert "equals <strong>true</strong>" in text
    assert "Fill <strong>Office Light</strong> with" in text
    assert "<code>#FFAA00</code>" in text
    assert 'Fill <strong class="id-value">gone-sink</strong>' in text  # unknown: the id
    assert "<code>#0080FF</code>" in text and "<code>#102030</code>" in text


# --- the web UI: state, timing and time windows ------------------------------------

HALL_ON = {"type": "enable_route", "target_id": "hall"}
HALL_OFF = {"type": "disable_route", "target_id": "hall"}


def _presence(**trigger_fields) -> dict:
    return {
        "type": "input_state", "sink_id": "src-1", "input_id": 0,
        "comparison": "eq", "value": True, **trigger_fields,
    }


def _logged_in_client(rules=()):
    inputs = InputEventManager(MagicMock(), None)
    inputs._load_input_states(
        "src-1",
        [{"id": 0, "name": "presence", "type": "motion", "value": True},
         {"id": 1, "name": "ambient", "type": "analog", "value": 12}],
    )
    client = _web_client(inputs, rules)
    assert client.post("/login", data={"username": "admin", "password": "pw"}).status_code == 302
    page = client.get("/rules").get_data(as_text=True)
    marker = 'name="csrf-token" content="'
    start = page.index(marker) + len(marker)
    client.csrf = {"X-CSRF-Token": page[start : page.index('"', start)]}
    return client


def test_the_new_kinds_of_rule_are_shown_in_words():
    from ltp_controller.rules import Rule

    written = [
        {"name": "Presence at night", "trigger": _presence(for_s=1, hold_s=300, stale_s=60),
         "actions": [HALL_ON], "exit_actions": [HALL_OFF],
         "during": {"from": "sunset", "to": "sunrise", "to_offset_min": -15}},
        {"name": "Evening light",
         "trigger": {"type": "input_state", "sink_id": "src-1", "input_id": 1,
                     "comparison": "lt", "value": 20, "release": 30},
         "actions": [HALL_ON], "exit_actions": [HALL_OFF]},
        {"name": "Touch",
         "trigger": {"type": "input_change", "sink_id": "src-1", "input_id": 0,
                     "comparison": "changed_to", "value": True, "cooldown_s": 10.5},
         "actions": [HALL_ON], "during": {"from": "22:00", "to": "06:00", "days": ["fri", "sat"]}},
        {"name": "Porch",
         "trigger": {"type": "time_window", "from": "sunset", "from_offset_min": -20, "to": "23:30"},
         "actions": [HALL_ON], "exit_actions": [HALL_OFF]},
        {"name": "Blinds",
         "trigger": {"type": "schedule", "at": "sunrise", "offset_min": 15, "days": ["sat", "sun"]},
         "actions": [HALL_ON]},
        {"name": "Plain time",
         "trigger": {"type": "schedule", "cron": "5 7 * * *", "jitter_minutes": 5.0},
         "actions": [HALL_ON]},
        {"name": "Hand cron", "trigger": {"type": "schedule", "cron": "*/10 * * * mon-fri"},
         "actions": [HALL_ON]},
    ]
    rules = [Rule.from_dict(rule) for rule in written]
    inputs = InputEventManager(MagicMock(), None)
    inputs._load_input_states(
        "src-1", [{"id": 0, "name": "presence", "type": "motion"},
                  {"id": 1, "name": "ambient", "type": "analog"}],
    )
    page = _web_client(inputs, rules).get("/rules").get_data(as_text=True)
    text = " ".join(page.split())
    presence = "<strong>presence</strong> (input 0) on <strong>Hall Radar</strong>"
    for words in (
        presence + " equals <strong>true</strong> (after 1 s; stays on 300 s; off if unreachable"
        " for 60 s), during <strong>sunset</strong> to <strong>sunrise</strong> (-15 min)",
        "is below <strong>20</strong>, until it is above <strong>30</strong>",
        presence + " changes to <strong>true</strong> (at most every 10.5 s), during"
        " <strong>22:00</strong> to <strong>06:00</strong> on <strong>fri, sat</strong>",
        "The time is from <strong>sunset</strong> (-20 min) to <strong>23:30</strong>",
        "At <strong>sunrise</strong> (+15 min) on <strong>sat, sun</strong>",
        "At <strong>07:05</strong> daily (up to 5 min later)",  # no longer "±5m jitter"
        "On cron <code>*/10 * * * mon-fri</code>",  # no longer "At 00:00 daily"
        '<span class="label">Afterwards:</span> <ul> <li>Disable route',
        "Location not set: rules that use sunrise or sunset wait for one.",
    ):
        assert words in text, words
    assert text.count('<span class="label">While:</span>') == 3  # the three level rules
    assert text.count('<span class="label">Afterwards:</span>') == 3


def test_the_api_gives_each_rule_its_status_and_the_file_does_not_get_it():
    client = _logged_in_client()
    made = client.post(
        "/api/rules",
        json={"name": "Presence at night", "trigger": _presence(hold_s=300), "actions": [HALL_ON],
              "exit_actions": [HALL_OFF], "during": {"from": "sunset", "to": "sunrise"}},
        headers=client.csrf,
    )
    assert made.status_code == 201
    rule = made.get_json()
    # The engine in this test is not started, so the rule has no state yet;
    # it needs the sun, and there is no location.
    assert rule["status"] == {
        "needs_location": True, "in_window": None,
        "state": None, "since": None, "seconds_left": None,
    }
    assert rule["exit_actions"] == [HALL_OFF]
    assert rule["during"] == {"from": "sunset", "to": "sunrise"}

    listed = client.get("/api/rules").get_json()
    assert [r["status"] for r in listed] == [rule["status"]]
    assert client.get(f"/api/rules/{rule['id']}").get_json()["status"] == rule["status"]
    assert "status" not in client.rule_engine.to_config()[0]  # what "Save Config" writes

    edge = client.post(
        "/api/rules",
        json={"name": "edge", "actions": [HALL_ON],
              "trigger": {"type": "input_change", "sink_id": "src-1", "input_id": 0,
                          "comparison": "changed_to", "value": True}},
        headers=client.csrf,
    ).get_json()
    assert edge["status"] == {}  # a plain edge rule has nothing to report


REFUSED_BY_THE_API = [
    ({"trigger": {"type": "input_state", "sink_id": "src-1", "input_id": 1,
                  "comparison": "gt", "value": 30, "release": 40}}, "at or below"),
    ({"trigger": _presence(), "during": {"from": "22:00", "to": "22:00"}}, "the same"),
    ({"trigger": _presence(), "during": {"from": "dusk", "to": "06:00"}}, "not a time"),
    ({"trigger": _presence(), "during": {"to": "06:00"}}, "from"),  # no "from" at all
    ({"trigger": _presence(), "during": "at night"}, "Invalid data"),
    ({"trigger": _presence(for_s=-1)}, "for_s"),
    ({"trigger": {"type": "time_window", "from": "18:00", "to": "18:00"}}, "the same"),
    ({"trigger": {"type": "schedule", "at": "noon"}}, "sunrise or sunset"),
    ({"trigger": {"type": "schedule", "cron": "0 18 * * *"}, "exit_actions": [HALL_OFF]},
     "exit_actions apply"),
]


@pytest.mark.parametrize("fields, words", REFUSED_BY_THE_API)
def test_a_rule_that_cannot_mean_what_it_says_is_a_400(fields, words):
    client = _logged_in_client()
    r = client.post(
        "/api/rules", json={"name": "bad", "actions": [HALL_ON], **fields}, headers=client.csrf
    )
    assert r.status_code == 400
    assert words in r.get_json()["error"]
    assert client.get("/api/rules").get_json() == []  # and nothing was created


def test_an_update_can_add_change_and_remove_the_new_parts():
    client = _logged_in_client()
    rule_id = client.post(
        "/api/rules",
        json={"name": "Presence", "trigger": _presence(), "actions": [HALL_ON]},
        headers=client.csrf,
    ).get_json()["id"]

    def put(**fields):
        return client.put(f"/api/rules/{rule_id}", json=fields, headers=client.csrf)

    night = {"from": "22:00", "to": "06:00"}
    r = put(trigger=_presence(hold_s=60), exit_actions=[HALL_OFF], during=night)
    assert r.status_code == 200
    assert (r.get_json()["during"], r.get_json()["exit_actions"]) == (night, [HALL_OFF])
    assert r.get_json()["status"]["in_window"] in (True, False)  # by the real clock

    r = put(name="Renamed")  # what is not mentioned stays
    assert (r.get_json()["during"], r.get_json()["exit_actions"]) == (night, [HALL_OFF])

    r = put(during={"from": "06:00", "to": "06:00"})  # refused: nothing changes
    assert r.status_code == 400
    assert client.get(f"/api/rules/{rule_id}").get_json()["during"] == night

    r = put(during=None, exit_actions=[])  # taken away again
    body = r.get_json()
    assert "during" not in body and "exit_actions" not in body


def test_a_hand_written_cron_survives_a_load_and_a_save_through_the_api():
    """The rule form used to show such a rule as "At 00:00 daily" and write
    its own cron over it. What the form sends back is what it was given."""
    from ltp_controller.rules import Rule

    written = {"type": "schedule", "cron": "*/10 * * * mon-fri", "jitter_minutes": 2.0}
    rule = Rule.from_dict({"id": "cron", "name": "Hand cron", "trigger": written,
                           "actions": [HALL_ON]})
    client = _logged_in_client([rule])
    loaded = client.get("/api/rules/cron").get_json()
    assert loaded["trigger"] == written
    saved = client.put(
        "/api/rules/cron",
        json={"name": loaded["name"], "enabled": loaded["enabled"], "trigger": loaded["trigger"],
              "actions": loaded["actions"], "exit_actions": [], "during": None},
        headers=client.csrf,
    )
    assert saved.status_code == 200
    assert client.rule_engine.to_config()[0]["trigger"] == written


def test_the_lists_the_form_is_built_from_have_the_new_values():
    client = _logged_in_client()
    comparisons = [c["value"] for c in client.get("/api/rules/comparison-ops").get_json()]
    assert comparisons == ["eq", "ne", "changed_to", "changed_from", "gt", "ge", "lt", "le"]
    types = [t["type"] for t in client.get("/api/rules/trigger-types").get_json()]
    assert types == ["input_change", "input_state", "schedule", "time_window"]
    page = client.get("/rules").get_data(as_text=True)
    for field in ("triggerForS", "triggerHoldS", "triggerRelease", "triggerCooldownS",
                  "triggerStaleS", "duringEnabled", "duringFromKind", "windowToKind",
                  "scheduleKind", "scheduleCron", "exitActionsList"):
        assert f'id="{field}"' in page, field
