"""A route gets its source back after the source has restarted.

A source keeps a subscription for as long as the control connection it was
made on. One that restarts forgets it. When the source is a microcontroller
the restart takes seconds and nothing says goodbye first: discovery never
sees it offline. Seen with the ToF source on 2026-12-03: the board had
restarted, its `info` said "No subscribers", and the controller still showed
the route as active, with no picture, until the route was made again.

The rule: a route with a network source watches the connection it subscribed
on, and connects and subscribes again when that connection is lost.

What these tests can do to a connection is reset it, which is what the
controller's end sees when a restarted device answers a keep-alive probe. A
device that has gone for good answers nothing; that case is the kernel's
(TCP keep-alive), and tests/test_libltp/test_transport_keepalive.py checks
that it is switched on with the timings meant.
"""

import asyncio
import json
import uuid

import pytest

from libltp import DiscoveredDevice
from libltp.types import SERVICE_TYPE_SINK, SERVICE_TYPE_SOURCE
from ltp_controller.controller import Controller
from ltp_controller.router import RouteMode, RouteStatus, RoutingEngine
from ltp_controller.sink_connection_pool import SinkConnectionPool

HOST = "127.0.0.1"

# The route notices within a second (its watch loop) and tries again 2 s later
# (its first reconnect delay); the rest is margin for a loaded machine.
RECOVERY_TIMEOUT_S = 10.0


class StandInDevice:
    """A source or a sink that says yes to everything on its control channel
    and remembers what it was asked, connection by connection."""

    def __init__(self):
        self.requests = []          # (connection number, request type)
        self.connections = 0
        self._open = {}             # connection number -> writer

    async def __aenter__(self):
        self._server = await asyncio.start_server(self._serve, HOST, 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self._server.close()
        self.restart()

    async def _serve(self, reader, writer):
        self.connections += 1
        number = self.connections
        self._open[number] = writer
        try:
            while line := await reader.readline():
                request = json.loads(line)
                self.requests.append((number, request["type"]))
                reply = {"type": request["type"].removesuffix("_request") + "_response",
                         "seq": request["seq"], "status": "ok",
                         "stream_id": f"stream-{number}", "udp_port": 9,
                         "device": {"name": "stand-in"}, "values": {}, "controls": []}
                writer.write(json.dumps(reply).encode() + b"\n")
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            self._open.pop(number, None)

    def subscriptions(self):
        """The connections a subscription was made on, in order."""
        return [number for number, kind in self.requests if kind == "subscribe"]

    def holds(self, number):
        """Whether this connection is still open at the device's end."""
        return number in self._open

    def restart(self):
        """Forget every connection without closing it: the other end gets a
        reset, as it does from a device that has restarted."""
        for writer in list(self._open.values()):
            writer.transport.abort()
        self._open.clear()


def discovered(controller, service_type, name, port, dim="8x8"):
    """Hand the controller a device as the mDNS browser would; returns its id."""
    device_id = uuid.uuid4()
    controller._on_device_discovered(DiscoveredDevice(
        name=name, service_type=service_type, host=HOST, port=port, device_id=device_id,
        display_name=name, description="", properties={"dim": dim}, addresses=[HOST]), True)
    return str(device_id)


async def until(condition, what, timeout=RECOVERY_TIMEOUT_S):
    try:
        async with asyncio.timeout(timeout):
            while not condition():
                await asyncio.sleep(0.05)
    except TimeoutError:
        raise AssertionError(f"never happened: {what}") from None


@pytest.fixture
async def rig():
    """A controller that knows one source and one sink, and its routing engine."""
    async with StandInDevice() as source, StandInDevice() as sink:
        controller = Controller()
        source_id = discovered(controller, SERVICE_TYPE_SOURCE, "source", source.port)
        discovered(controller, SERVICE_TYPE_SINK, "sink", sink.port)
        pool = SinkConnectionPool(controller)
        await pool.start()
        engine = RoutingEngine(controller)
        engine.set_connection_pool(pool)
        await engine.start()
        try:
            yield controller, engine, source, sink, source_id
        finally:
            await engine.stop()
            await pool.stop()


async def restart_and_expect_a_new_subscription(engine, route, source):
    await until(lambda: route.status == RouteStatus.CONNECTED, "the route connecting")
    first, = source.subscriptions()

    source.restart()

    await until(lambda: len(source.subscriptions()) == 2, "a second subscription")
    await until(lambda: route.status == RouteStatus.CONNECTED, "the route connecting again")
    second = source.subscriptions()[1]
    assert second != first and source.holds(second)
    assert route.error_message is None


@pytest.mark.parametrize("mode", [RouteMode.PROXY, RouteMode.DIRECT], ids=lambda mode: mode.value)
async def test_a_route_subscribes_again_after_its_source_restarts(rig, mode):
    controller, engine, source, sink, source_id = rig
    route = engine.create_route("source to sink", source_id, controller.get_sink("sink").id, mode=mode)
    await restart_and_expect_a_new_subscription(engine, route, source)


async def test_a_route_to_a_group_subscribes_again_after_its_source_restarts(rig):
    controller, engine, source, sink, source_id = rig
    group = controller.sink_group_manager.create("group", [controller.get_sink("sink").id])
    route = engine.create_route("source to group", source_id, group.id)
    await restart_and_expect_a_new_subscription(engine, route, source)


async def test_a_route_whose_source_stays_is_left_alone(rig):
    """The watch must not take a quiet connection for a lost one: once the
    stream runs nothing is said on it, and keep-alive probes go unseen."""
    controller, engine, source, sink, source_id = rig
    route = engine.create_route("source to sink", source_id, controller.get_sink("sink").id)
    await until(lambda: route.status == RouteStatus.CONNECTED, "the route connecting")
    # Longer than the keep-alive's whole give-up time (5 + 3 x 2 s) would be
    # the full proof; this covers the first probes and the watch loop.
    await asyncio.sleep(7.0)
    assert route.status == RouteStatus.CONNECTED
    assert source.subscriptions() == [source.subscriptions()[0]]
