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
    rule_engine = MagicMock(rules=list(rules))
    app = create_app(
        controller=controller, router=MagicMock(routes=[]), web_security=settings,
        keystore=KeyStore(), input_manager=inputs, rule_engine=rule_engine,
    )
    return app.test_client()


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
