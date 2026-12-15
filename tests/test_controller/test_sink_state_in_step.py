"""What the controller and a sink know of each other stays in step.

Seen on 2026-12-15 with ltp_stream_serial: its display said "buffer" while
the Sinks page showed frame_buffer unchecked. The sink had switched it on for
a route and said so; the controller ignored that. And where two routes shared
the sink, the STOP of the first to end was never sent, so the sink counted
its stream as running for good and never switched frame_buffer off.
"""

import asyncio
from types import SimpleNamespace

import pytest

from libltp import Message, MessageType, control_changed
from ltp_controller.controller import Controller
from ltp_controller.router import Route, RouteStatus, RoutingEngine


def _controller(sink):
    controller = Controller()
    controller.get_sink = lambda sink_id: sink if sink_id == "s" else None
    return controller


def test_a_control_the_sink_changed_is_taken_over():
    sink = SimpleNamespace(name="strip", backend_connected=True,
                           control_values={"frame_buffer": False, "speed": 5})
    _controller(sink)._handle_unsolicited_message("s", control_changed({"frame_buffer": True}))
    assert sink.control_values == {"frame_buffer": True, "speed": 5}


def test_the_serial_link_state_is_not_a_control():
    sink = SimpleNamespace(name="strip", backend_connected=True, control_values={})
    _controller(sink)._handle_unsolicited_message(
        "s", control_changed({"__serial_connected__": False}))
    assert sink.backend_connected is False and sink.control_values == {}


class Pool:
    def __init__(self):
        self.stopped = []

    async def request(self, sink_id, message, timeout=5.0):
        assert message.type == MessageType.STREAM_CONTROL
        self.stopped.append(message.data["stream_id"])
        return Message(MessageType.STREAM_CONTROL_RESPONSE, 1, status="ok")


@pytest.mark.parametrize("capabilities, sent", [
    ({"stream_stop": "single"}, ["stream-1", "stream-2"]),
    ({}, ["stream-2"]),    # a sink that may go dark on any STOP
    (None, ["stream-2"]),  # not known yet
])
def test_stop_of_a_route_that_shares_its_sink(capabilities, sent):
    sink = SimpleNamespace(name="strip", capabilities=capabilities)
    pool = Pool()
    engine = RoutingEngine(_controller(sink), connection_pool=pool)
    routes = []
    for n in (1, 2):
        route = Route.from_dict({"id": f"r{n}", "name": f"r{n}", "source_id": "x", "sink_id": "s"})
        route.status = RouteStatus.CONNECTED
        route._sink_stream_id = f"stream-{n}"
        engine._routes[route.id] = route
        routes.append(route)

    async def end_both():
        for route in routes:
            await engine._cleanup_route(route)

    asyncio.run(end_both())
    assert pool.stopped == sent
