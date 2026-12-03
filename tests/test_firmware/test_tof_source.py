"""The VL53L5CX source firmware (arduino/ltp_tof_source), run on the host.

The real sketch is compiled for the host (tof_source_host.py) and used the way
a controller uses a source: its control channel over TCP and its frames over
UDP, both through libltp, the controller's own code. The sensor is made up by
the harness, which ranges the scene a test sets and goes wrong on request.

What is checked:

- start-up: the pins it drives, how it sets the sensor up, what it advertises;
- the control channel: capability, subscribe, stream control, controls, and
  what it answers to requests it cannot carry out or cannot read;
- frames: who gets them, at what rate, and when they stop;
- the picture: which zone lands on which pixel for every rotation, the 4 x 4
  mode, the palettes against those of ltp-thermal-source, the range;
- the sensor going wrong: absent, failing to start, unplugged, stalled,
  without its INT wire, hanging the driver (the watchdog);
- the network going wrong: WiFi lost, too many connections, peers that vanish;
- the controller itself: its Controller and RoutingEngine take the device in
  as discovery would hand it over, show its controls, set them, and route its
  frames to a stand-in sink;
- the USB console and the settings kept in flash.

Not covered, because nothing here can show it: the sensor itself, SparkFun's
library and the I2C bus; the ESP32's WiFi, mDNS and flash; which way up the
picture is on the real carrier. Those are for the board to show.
"""

import asyncio
import json
import re
import socket
import struct
import uuid

import numpy as np
import pytest

from libltp.controls import controls_from_list
from libltp.discovery import DiscoveredDevice
from libltp.protocol import (
    capability_request,
    control_get,
    control_set,
    stream_control,
    subscribe,
)
from libltp.transport import ControlClient, DataReceiver
from libltp.types import (
    SERVICE_TYPE_SINK,
    SERVICE_TYPE_SOURCE,
    ColorFormat,
    Encoding,
    ErrorCode,
    MessageType,
    StreamAction,
)
from ltp_controller.controller import Controller
from ltp_controller.router import RouteStatus, RoutingEngine
from ltp_thermal_source import palettes

from .tof_source_host import EXIT_RESTART, EXIT_WATCHDOG, Board, build, missing

pytestmark = pytest.mark.skipif(missing() is not None, reason=missing() or "")

HOST = "127.0.0.1"

# As in the sketch's config.h and tof_settings.h.
SIDE = 8
PIXELS = 64
MAX_STREAMS = 6
MAX_TCP_CLIENTS = 8
LINE_BUFFER = 1024
RATE_8X8, RATE_4X4 = 15, 60
RANGE_LIMIT_MM = 4000
LOOP_WATCHDOG_S = 30
AFTER_WATCHDOG_S = 60
STALL_MS, PROBE_MS, RETRY_MS, SAVE_DELAY_MS, WIFI_RETRY_MS = 4000, 2000, 5000, 3000, 5000
LED_ON = 0
# Changes of the LED's level per second: it is on for half of each period
# (LED_NO_SENSOR_MS 200, LED_NO_WIFI_MS 1000).
BLINK_NO_SENSOR, BLINK_NO_WIFI = 10.0, 2.0
DEFAULT_NAME = "VL53L5CX ToF"

# The XIAO ESP32-C6's pins, as the circuit in config.h has them.
PIN_LPN, PIN_INT, PIN_SDA, PIN_SCL = 2, 21, 22, 23

# The controls, in the order the firmware lists them, with their defaults.
DEFAULTS = {
    "palette": "ironbow",
    "auto_range": True,
    "range_min": 0,
    "range_max": 2000,
    "invert": False,
    "master_brightness": 1.0,
    "rotation": "0",
    "mirror": False,
    "resolution": "8x8",
    "rate": 15,
    "sharpener": 14,
    "target_order": "strongest",
}

# The 'ramp' scene of the harness: zone i at RAMP_FIRST_MM + RAMP_STEP_MM * i.
RAMP_FIRST_MM, RAMP_STEP_MM = 100, 50


# ----------------------------------------------------------------------------
# Boards
# ----------------------------------------------------------------------------

@pytest.fixture(scope="module")
def exe(tmp_path_factory):
    return build(tmp_path_factory.mktemp("tof_source"))


@pytest.fixture(scope="module")
def four_wire_exe(tmp_path_factory):
    return build(tmp_path_factory.mktemp("tof_four_wire"), four_wire=True)


@pytest.fixture(scope="module")
def flash(exe, tmp_path_factory):
    """A settings store with WiFi set up the way a user does it: at the console."""
    nvs = tmp_path_factory.mktemp("tof_flash") / "nvs.bin"
    board = Board(exe, nvs)
    try:
        board.wait_log(r"^setup done$")
        assert "WiFi: No credentials configured. Use: wifi <ssid> <password>" in board.console
        board.type("wifi testnet pass word", until="Use 'reboot' to connect")
        board.type("reboot")
        assert board.wait_exit() == EXIT_RESTART
    finally:
        board.close()
    return nvs.read_bytes()


@pytest.fixture
def launch(exe, flash, tmp_path):
    """Power a board up: launch(start="sensor absent", speed=20, ...)."""
    boards = []

    def power_up(program=None, nvs=None, wait=True, **options):
        if nvs is None:
            nvs = tmp_path / f"nvs{len(boards)}.bin"
            nvs.write_bytes(flash)
        board = Board(program or exe, nvs, **options)
        board.nvs = nvs
        boards.append(board)
        if wait:
            assert board.port
            board.wait_ranging()
        return board

    yield power_up
    failures = []
    for board in boards:
        try:
            board.close()
        except AssertionError as failure:
            failures.append(failure)
    if failures:
        raise failures[0]


@pytest.fixture
def board(launch):
    return launch()


def restart(launch, board, **options):
    """Reboot from the console and power up again on the same flash."""
    board.type("reboot")
    assert board.wait_exit() == EXIT_RESTART
    return launch(nvs=board.nvs, **options)


# ----------------------------------------------------------------------------
# The network, as the controller uses it
# ----------------------------------------------------------------------------

class Session:
    """A control connection, made with the controller's client."""

    def __init__(self, board):
        self.client = ControlClient(HOST, board.port)

    async def __aenter__(self):
        await self.client.connect()
        return self

    async def __aexit__(self, *exc):
        await self.client.close()

    async def ask(self, message):
        return await self.client.request(message, timeout=3.0)

    async def capability(self):
        reply = await self.ask(capability_request(0))
        assert reply.type == MessageType.CAPABILITY_RESPONSE
        return reply.data["device"]

    async def get(self, *ids):
        reply = await self.ask(control_get(0, list(ids) or None))
        assert reply.type == MessageType.CONTROL_GET_RESPONSE
        assert reply.data["status"] == "ok"
        return reply.data["values"]

    async def set(self, **values):
        reply = await self.ask(control_set(0, values))
        assert reply.type == MessageType.CONTROL_SET_RESPONSE
        return reply.data

    async def must_set(self, **values):
        reply = await self.set(**values)
        assert reply["status"] == "ok", reply
        return reply["applied"]

    async def subscribe(self, listener):
        """Subscribe as the router does: where to send, nothing else that matters."""
        reply = await self.ask(
            subscribe(0, [SIDE, SIDE], "rgb", 30, callback_host=HOST, callback_port=listener.port)
        )
        assert reply.type == MessageType.SUBSCRIBE_RESPONSE
        return reply.data

    async def stream(self, stream_id, action):
        reply = await self.ask(stream_control(0, stream_id, action))
        assert reply.type == MessageType.STREAM_CONTROL_RESPONSE
        return reply.data


class Listener:
    """Where frames are sent: the controller's UDP receiver."""

    def __init__(self):
        self.packets = []
        self._receiver = DataReceiver(HOST)
        self._arrived = asyncio.Event()

    async def __aenter__(self):
        self._receiver.handler = self._take
        await self._receiver.start()
        return self

    async def __aexit__(self, *exc):
        await self._receiver.stop()

    def _take(self, packet):
        self.packets.append(packet)
        self._arrived.set()

    @property
    def port(self):
        return self._receiver.actual_port

    async def frames(self, count=1, timeout=3.0):
        """The next `count` frames to arrive."""
        first = len(self.packets)
        async with asyncio.timeout(timeout):
            while len(self.packets) < first + count:
                self._arrived.clear()
                await self._arrived.wait()
        return self.packets[first:first + count]

    async def picture(self):
        """A frame drawn after whatever was just changed: 8 x 8 x 3.

        The two frames before it are let go by: one may have been on its way.
        """
        packet = (await self.frames(3))[-1]
        return np.asarray(packet.pixel_data, dtype=np.uint8).reshape(SIDE, SIDE, 3)

    async def _landed(self):
        """Take in the frames that have already arrived."""
        idle = 0
        while idle < 3:
            before = len(self.packets)
            await asyncio.sleep(0)
            idle = idle + 1 if len(self.packets) == before else 0

    async def rate(self, board, ms):
        """Frames per second, over about this much of the firmware's time."""
        await self._landed()
        started = board.now()
        await self._landed()
        first = len(self.packets)
        await asyncio.sleep(ms / 1000.0 / board.speed)
        ended = board.now()
        await self._landed()
        return (len(self.packets) - first) * 1000.0 / (ended - started)

    async def silent(self, board, ms):
        """Whether no frame arrives in this much of the firmware's time."""
        await asyncio.sleep(0.02)       # what was on its way has landed
        await self._landed()
        before = len(self.packets)
        until = board.now() + ms
        while board.now() < until:
            await asyncio.sleep(0.01)
        await self._landed()
        return len(self.packets) == before


async def raw_connection(board):
    return await asyncio.open_connection(HOST, board.port)


async def raw_ask(board, line, replies=1):
    """Send bytes on a connection of their own; the reply lines, parsed."""
    reader, writer = await raw_connection(board)
    try:
        writer.write(line)
        await writer.drain()
        return [json.loads(await asyncio.wait_for(reader.readline(), 3.0)) for _ in range(replies)]
    finally:
        writer.close()
        await writer.wait_closed()


def blinks_at(rate, wanted):
    return 0.8 * wanted <= rate <= 1.2 * wanted


def near(rate, hz):
    """Whether a measured frame rate is the sensor's. The measurement is a
    frame or two out at either end."""
    return abs(rate - hz) <= 0.12 * hz


# ----------------------------------------------------------------------------
# Start-up
# ----------------------------------------------------------------------------

def test_wifi_is_set_up_at_the_console_and_kept(board):
    """The flash fixture typed `wifi testnet pass word`; this power-up used it."""
    assert "wifi begin testnet" in board.log
    info = board.type("info", until="Type 'zones'")
    assert "WiFi SSID: testnet" in info
    assert "IP Address: 127.0.0.1  (vl53l5cx-tof.local)" in info
    assert "Last restart: power-on" in info


def test_pins_and_sensor_set_up(board):
    log = board.log
    # LPn: taken low, then held high, before anything is said on the bus.
    low, high = log.index(f"pin {PIN_LPN} 0"), log.index(f"pin {PIN_LPN} 1")
    begin = log.index("sensor begin 0x29")
    assert f"pinmode {PIN_LPN} 1" in log[:low]
    assert low < high < begin
    assert not board.logged(rf"^pin {PIN_LPN} 0$", since=high)

    # INT: an input with its pull-up on, and an interrupt.
    assert f"pinmode {PIN_INT} 2" in log
    assert f"interrupt on pin {PIN_INT}" in log
    assert f"wire begin sda={PIN_SDA} scl={PIN_SCL} hz=400000" in log
    assert log.index("wire buffer 256") < log.index(f"wire begin sda={PIN_SDA} scl={PIN_SCL} hz=400000")

    # The sensor: larger transfers once it runs, resolution before rate (the
    # made-up sensor, like the real one, starts at 4 x 4 and 1 Hz), and
    # nothing asked of it that it refused.
    order = [log.index(line, begin) for line in (
        "sensor packet 128", "sensor resolution 64", "sensor rate 15",
        "sensor sharpener 14", "sensor order strongest", "sensor start 64 zones 15 Hz")]
    assert order == sorted(order)
    assert not board.logged(r"refuse|stop")
    assert board.driver_objects() == 2


def test_watchdog_is_set(board):
    assert f"watchdog limit {LOOP_WATCHDOG_S * 1000} ms panic=1" in board.log
    assert board.log.index("watchdog on") > board.log.index(f"watchdog limit {LOOP_WATCHDOG_S * 1000} ms panic=1")


def advertised(board):
    """The TXT records the firmware has set, later values over earlier ones."""
    board.wait_log(r"^mdns txt .* rate=")
    records = {}
    for line in board.logged(r"^mdns txt "):
        key, _, value = line[len("mdns txt _ltp-source._tcp "):].partition("=")
        records[key] = value
    return records


def test_advertised_as_a_source(board):
    assert "mdns begin vl53l5cx-tof" in board.log
    assert "mdns service _ltp-source._tcp port 5000" in board.log
    records = advertised(board)
    assert records == {
        "ver": "0.1",
        "name": DEFAULT_NAME,
        "desc": "VL53L5CX 8x8 time-of-flight distance sensor",
        "id": records["id"],
        "ctrl": "1",
        "output": "8x8",
        "color": "rgb",
        "rate": "15",
        "mode": "stream",
        "data": "visual",
    }
    # The controller takes the id as a UUID and the picture size from `output`
    # (router._get_dimensions).
    assert str(uuid.UUID(records["id"])) == records["id"]
    assert [int(d) for d in records["output"].split("x")] == [SIDE, SIDE]


# ----------------------------------------------------------------------------
# Capability and controls
# ----------------------------------------------------------------------------

async def test_capability(board):
    async with Session(board) as session:
        device = await session.capability()
    assert device["id"] == advertised(board)["id"]
    assert device["name"] == DEFAULT_NAME
    assert device["output_dimensions"] == [SIDE, SIDE]
    assert device["color_format"] == "rgb"
    assert device["rate"] == RATE_8X8
    assert device["mode"] == "stream"
    assert device["source_type"] == "sensor"
    assert device["firmware_name"] == "ltp-tof-source"
    assert device["git_commit"] == "hostrun"
    assert device["build_date"] == "20261203"

    # The controller's own model takes every control as it is described.
    controls = {control.id: control for control in controls_from_list(device["controls"])}
    assert list(controls) == list(DEFAULTS) + ["sensor_status"]
    for control_id, value in DEFAULTS.items():
        assert controls[control_id].value == value, control_id
        assert not controls[control_id].readonly
    assert controls["sensor_status"].readonly
    assert controls["sensor_status"].value == "ranging 8x8 at 15 Hz"
    assert [option.value for option in controls["palette"].options] == [
        "ironbow", "heat", "grayscale", "arctic", "rainbow"]
    assert [option.value for option in controls["rotation"].options] == ["0", "90", "180", "270"]
    assert (controls["rate"].min, controls["rate"].max) == (1, RATE_8X8)
    assert (controls["range_max"].min, controls["range_max"].max) == (0, RANGE_LIMIT_MM)
    assert (controls["master_brightness"].min, controls["master_brightness"].max) == (0.0, 1.0)

    # Whole-number controls are whole numbers on the wire: the web page shows
    # a number control with a step of 1 or more as an integer.
    described = {control["id"]: control for control in device["controls"]}
    for control_id in ("range_min", "range_max", "rate", "sharpener"):
        for key in ("min", "max", "step", "value"):
            assert isinstance(described[control_id][key], int), (control_id, key)


async def test_control_get(board):
    async with Session(board) as session:
        values = await session.get()
        assert values == {**DEFAULTS, "sensor_status": "ranging 8x8 at 15 Hz"}
        assert await session.get("palette", "rate", "no_such_control") == {"palette": "ironbow", "rate": 15}


async def test_control_set(board):
    async with Session(board) as session:
        applied = await session.must_set(palette="heat", invert=True, range_max=1500,
                                         master_brightness=0.5, rotation="90", sharpener=20)
        assert applied == {"palette": "heat", "invert": True, "range_max": 1500,
                           "master_brightness": 0.5, "rotation": "90", "sharpener": 20}
        values = await session.get()
        assert values == {**DEFAULTS, **applied, "sensor_status": "ranging 8x8 at 15 Hz"}

        # What the web page sends for an enum whose options look like numbers,
        # and for a checkbox, in the forms a caller may use.
        assert await session.must_set(rotation=180) == {"rotation": "180"}
        assert await session.must_set(mirror=1) == {"mirror": True}
        assert await session.must_set(range_min="250") == {"range_min": 250}


async def test_control_set_refusals(board):
    async with Session(board) as session:
        reply = await session.set(palette="plaid", range_max=5000, no_such_control=1,
                                  sensor_status="fine", invert="maybe", rate="fast",
                                  sharpener=None, mirror=True)
        assert reply["status"] == "partial"
        assert reply["applied"] == {"mirror": True}
        errors = reply["errors"]
        assert set(errors) == {"palette", "range_max", "no_such_control", "sensor_status",
                               "invert", "rate", "sharpener"}
        assert errors["no_such_control"] == {"code": ErrorCode.NOT_FOUND,
                                             "message": "Unknown control: no_such_control"}
        assert errors["sensor_status"]["code"] == ErrorCode.READONLY
        for control_id in ("palette", "range_max", "invert", "rate", "sharpener"):
            assert errors[control_id]["code"] == ErrorCode.INVALID_VALUE, control_id
        assert errors["palette"]["message"] == "plaid is not one of the options of palette"
        assert errors["range_max"]["message"] == "range_max must be between 0 and 4000"

        # Nothing that was refused took effect.
        assert await session.get() == {**DEFAULTS, "mirror": True,
                                       "sensor_status": "ranging 8x8 at 15 Hz"}

        # A request the firmware cannot read as a control_set at all.
        reply = (await session.ask(control_set(0, None))).data
        assert reply["status"] == "error" and reply["code"] == ErrorCode.INVALID_FORMAT


async def test_rate_goes_with_resolution(board):
    async with Session(board) as session:
        reply = await session.set(rate=30)
        assert reply["status"] == "partial"
        assert reply["errors"]["rate"] == {
            "code": ErrorCode.INVALID_VALUE,
            "message": "8x8 ranges at 15 Hz at most; set resolution to 4x4 for up to 60",
        }

        # Both in one message, the rate first: the resolution is still seen to first.
        since = len(board.log)
        reply = (await session.ask(control_set(0, {"rate": 60, "resolution": "4x4"}))).data
        assert reply["status"] == "ok", reply
        board.wait_log(r"^sensor start 16 zones 60 Hz$", since)
        assert board.logged(r"^sensor ", since)[:6] == [
            "sensor stop", "sensor resolution 16", "sensor rate 60",
            "sensor sharpener 14", "sensor order strongest", "sensor start 16 zones 60 Hz"]

        device = await session.capability()
        rate = next(control for control in device["controls"] if control["id"] == "rate")
        assert (rate["max"], rate["value"], device["rate"]) == (RATE_4X4, 60, 60)
        assert advertised(board)["rate"] == "60"
        assert (await session.get("sensor_status"))["sensor_status"] == "ranging 4x4 at 60 Hz"

        # Back to 8 x 8: the rate comes down with it, to what 8 x 8 can do.
        since = len(board.log)
        assert await session.must_set(resolution="8x8") == {"resolution": "8x8"}
        board.wait_log(r"^sensor start 64 zones 15 Hz$", since)
        assert not board.logged(r"refuse", since)
        assert (await session.get("rate"))["rate"] == RATE_8X8
        assert advertised(board)["rate"] == "15"


async def test_changing_the_sensor_restarts_ranging_once(board):
    """A change of rate stops the sensor, sets it up and starts it: no more."""
    console = len(board.console)
    async with Listener() as listener, Session(board) as session:
        assert (await session.subscribe(listener))["status"] == "ok"
        since = len(board.log)
        await session.must_set(rate=10)
        board.wait_log(r"^sensor start 64 zones 10 Hz$", since)
        rate = await listener.rate(board, 2000)
        assert near(rate, 10), rate
    assert len(board.logged(r"^sensor stop$", since)) == 1
    assert len(board.logged(r"^sensor start ", since)) == 1
    assert not board.logged(r"^sensor begin", since)
    assert "no frames" not in board.console[console:]

    # Controls that only change the picture leave the sensor alone.
    since = len(board.log)
    async with Session(board) as session:
        await session.must_set(palette="arctic", invert=True, auto_range=False, range_min=100,
                               range_max=900, master_brightness=0.3, rotation="270", mirror=True)
        await session.must_set(rate=10, sharpener=DEFAULTS["sharpener"], target_order="strongest",
                               resolution="8x8")
        await session.get()
    assert not board.logged(r"^sensor ", since)


# ----------------------------------------------------------------------------
# Streams
# ----------------------------------------------------------------------------

async def test_frames_reach_a_subscriber(board):
    async with Listener() as listener, Session(board) as session:
        reply = await session.subscribe(listener)
        assert reply["status"] == "ok"
        assert reply["actual"] == {"dimensions": [SIDE, SIDE], "color": "rgb", "rate": RATE_8X8}
        stream_id = reply["stream_id"]
        assert re.fullmatch(r"[0-9a-f]{8}", stream_id)

        packets = await listener.frames(5)
        assert [packet.sequence for packet in packets] == [1, 2, 3, 4, 5]
        for packet in packets:
            assert packet.color_format == ColorFormat.RGB
            assert packet.encoding == Encoding.RAW
            assert packet.pixel_count == PIXELS
            assert packet.chunk_index == 0

        rate = await listener.rate(board, 3000)
        assert near(rate, RATE_8X8), rate

        info = board.type("info", until="Type 'zones'")
        assert re.search(rf"  {stream_id} -> 127\.0\.0\.1:{listener.port}  running, \d+ sent, 0 failed", info)
        total, by_int, polled, hz = (int(n) for n in re.search(
            r"Frames: (\d+) \((\d+) by INT, (\d+) by polling\), (\d+) per second", info).groups())
        assert total >= len(listener.packets) > 30
        assert (by_int, polled) == (total, 0)
        assert 14 <= hz <= 16

        # The router's goodbye: stop the stream, then close.
        assert await session.stream(stream_id, StreamAction.STOP) == {"status": "ok", "stream_id": stream_id}
        assert await listener.silent(board, 1000)
    assert "No subscribers" in board.type("info", until="Type 'zones'")


async def test_pause_and_start(board):
    async with Listener() as listener, Session(board) as session:
        stream_id = (await session.subscribe(listener))["stream_id"]
        await listener.frames(2)
        assert (await session.stream(stream_id, StreamAction.PAUSE))["status"] == "ok"
        assert await listener.silent(board, 1000)
        last = listener.packets[-1].sequence
        assert "paused" in board.type("info", until="Type 'zones'")

        assert (await session.stream(stream_id, StreamAction.START))["status"] == "ok"
        resumed = await listener.frames(2)
        assert [packet.sequence for packet in resumed] == [last + 1, last + 2]

        # A stream that is not there: stopping it is done already, the rest is an error.
        assert (await session.stream("feedface", StreamAction.STOP))["status"] == "ok"
        for action in (StreamAction.PAUSE, StreamAction.START):
            reply = await session.stream("feedface", action)
            assert (reply["status"], reply["code"]) == ("error", ErrorCode.NOT_FOUND)


async def test_a_stream_ends_with_its_connection(board):
    """A controller that goes away without a word takes its stream with it."""
    async with Listener() as listener:
        async with Session(board) as session:
            assert (await session.subscribe(listener))["status"] == "ok"
            await listener.frames(2)
        board.wait_console(r"WiFi: Client \d disconnected")
        assert await listener.silent(board, 1000)
    assert "No subscribers" in board.type("info", until="Type 'zones'")


async def test_each_subscriber_has_its_own_stream(board):
    async with Listener() as first, Listener() as second:
        async with Session(board) as one, Session(board) as two:
            a = (await one.subscribe(first))["stream_id"]
            await first.frames(3)
            b = (await two.subscribe(second))["stream_id"]
            assert a != b
            assert (await second.frames(2))[0].sequence == 1
            assert first.packets[-1].sequence > 3

            # The same connection asking again for the same place keeps its stream.
            assert (await one.subscribe(first))["stream_id"] == a
            assert len(re.findall(r" -> 127\.0\.0\.1:", board.type("info", until="Type 'zones'"))) == 2

            # One going leaves the other running.
            await two.client.close()
            board.wait_console(r"WiFi: Client \d disconnected")
            assert await second.silent(board, 1000)
            await first.frames(2)


async def test_every_stream_in_use(board):
    async with Session(board) as session:
        listeners = [Listener() for _ in range(MAX_STREAMS + 1)]
        for listener in listeners:
            await listener.__aenter__()
        try:
            ids = []
            for listener in listeners[:MAX_STREAMS]:
                reply = await session.subscribe(listener)
                assert reply["status"] == "ok"
                ids.append(reply["stream_id"])
            assert len(set(ids)) == MAX_STREAMS

            # What the router shows as the reason its route failed.
            refused = await session.subscribe(listeners[MAX_STREAMS])
            assert refused == {"status": "error", "code": ErrorCode.BUSY,
                               "message": "every stream this source has is in use"}
            for listener in listeners[:MAX_STREAMS]:
                await listener.frames(1)

            await session.stream(ids[0], StreamAction.STOP)
            assert (await session.subscribe(listeners[MAX_STREAMS]))["status"] == "ok"
            await listeners[MAX_STREAMS].frames(1)
        finally:
            for listener in listeners:
                await listener.__aexit__(None, None, None)


async def test_subscribe_needs_somewhere_to_send(board):
    async with Session(board) as session:
        for callback in (None, {"host": HOST}, {"port": 9000}, {"host": HOST, "port": 0},
                         {"host": HOST, "port": 70000}, {"host": "controller.local", "port": 9000},
                         {"host": "::1", "port": 9000}, {"host": "300.1.1.1", "port": 9000},
                         {"host": "1.2.3.4.5", "port": 9000}):
            message = subscribe(0, [SIDE, SIDE])
            if callback is not None:
                message.data["callback"] = callback
            reply = (await session.ask(message)).data
            assert reply["status"] == "error", callback
            assert reply["code"] == ErrorCode.INVALID_FORMAT
            assert "stream_id" not in reply
    assert "No subscribers" in board.type("info", until="Type 'zones'")


# ----------------------------------------------------------------------------
# Requests the firmware cannot read
# ----------------------------------------------------------------------------

async def test_unreadable_requests(board):
    for line in (b"not json\n", b"[1, 2, 3]\n", b'"capability_request"\n', b'{"type": 5}\n',
                 b'{"seq": 3}\n'):
        (reply,) = await raw_ask(board, line)
        assert reply["type"] == "error", line
        assert (reply["code"], reply["error"]) == (ErrorCode.INVALID_FORMAT, "INVALID_FORMAT")

    # A sink's message, sent to a source.
    (reply,) = await raw_ask(board, b'{"type": "stream_setup", "seq": 9}\n')
    assert reply == {"type": "error", "seq": 9, "code": ErrorCode.INVALID_FORMAT,
                     "error": "INVALID_FORMAT",
                     "message": "message type not supported by this source"}

    # No seq asked with, none answered with; any seq is given back as it came.
    (reply,) = await raw_ask(board, b'{"type": "control_get", "ids": ["rate"]}\n')
    assert reply == {"type": "control_get_response", "status": "ok", "values": {"rate": 15}}
    (reply,) = await raw_ask(board, b'{"type": "control_get", "ids": ["rate"], "seq": "seven"}\n')
    assert reply["seq"] == "seven"


async def test_lines_however_they_arrive(board):
    # Two requests in one piece, CR LF and a blank line between them.
    replies = await raw_ask(
        board, b'{"type":"control_get","seq":1,"ids":["rate"]}\r\n\n{"type":"control_get","seq":2,"ids":["palette"]}\n',
        replies=2)
    assert [reply["seq"] for reply in replies] == [1, 2]
    assert replies[1]["values"] == {"palette": "ironbow"}

    # One request in two pieces.
    reader, writer = await raw_connection(board)
    try:
        writer.write(b'{"type":"control_get","seq":5,')
        await writer.drain()
        await asyncio.sleep(0.1)
        writer.write(b'"ids":["rate"]}\n')
        reply = json.loads(await asyncio.wait_for(reader.readline(), 3.0))
        assert reply == {"type": "control_get_response", "seq": 5, "status": "ok", "values": {"rate": 15}}

        # A line longer than the firmware holds is answered, not acted on in
        # part, and the connection carries on after it.
        padding = b" " * (2 * LINE_BUFFER)
        writer.write(b'{"type":"control_set","seq":6,"values":{"palette":"heat"},"pad":"' + padding + b'"}\n')
        reply = json.loads(await asyncio.wait_for(reader.readline(), 3.0))
        assert reply == {"type": "error", "code": ErrorCode.INVALID_FORMAT,
                         "error": "INVALID_FORMAT", "message": "message too long"}
        writer.write(b'{"type":"control_get","seq":7,"ids":["palette"]}\n')
        reply = json.loads(await asyncio.wait_for(reader.readline(), 3.0))
        assert (reply["seq"], reply["values"]) == (7, {"palette": "ironbow"})

        # The longest line that fits: one byte short of the buffer.
        request = b'{"type":"control_get","seq":8,"ids":["rate"],"pad":"'
        request += b"x" * (LINE_BUFFER - 1 - len(request) - 2) + b'"}'
        assert len(request) == LINE_BUFFER - 1
        writer.write(request + b"\n")
        reply = json.loads(await asyncio.wait_for(reader.readline(), 3.0))
        assert (reply["seq"], reply["values"]) == (8, {"rate": 15})
    finally:
        writer.close()
        await writer.wait_closed()


@pytest.mark.parametrize("closed_shows", ["late", "early"])
async def test_a_request_sent_and_not_waited_for(board, closed_shows):
    """The peer closes at once; the request is still carried out, whether or
    not the WiFi library counts the connection as closed before it is read."""
    board.command(f"closed {closed_shows}")
    since = len(board.console)
    # A plain socket: sent and closed in one go, with no event loop to come
    # round in between, so that the request and the close arrive together.
    with socket.create_connection((HOST, board.port)) as peer:
        peer.sendall(b'{"type":"control_set","seq":1,"values":{"palette":"arctic"}}\n')
    board.wait_console(r"WiFi: Client \d disconnected", since)
    async with Session(board) as session:
        assert (await session.get("palette"))["palette"] == "arctic"


# ----------------------------------------------------------------------------
# The picture
# ----------------------------------------------------------------------------

def sensor_view(side=SIDE):
    """Zone numbers where the picture shows them with no rotation and no mirror.

    The sensor's rows from the top, each read from right to left: the order
    SparkFun's example prints them in, "to reflect reality". At 4 x 4 every
    zone covers a 2 x 2 block.
    """
    zones = np.arange(side * side).reshape(side, side)[:, ::-1]
    block = SIDE // side
    return np.kron(zones, np.ones((block, block), dtype=int))


def turned(view, rotation, mirror):
    """The picture after `rotation` degrees clockwise, then a left-right flip."""
    view = np.rot90(view, k=-(rotation // 90))
    return np.fliplr(view) if mirror else view


def zones_shown(picture):
    """Which zone of the ramp scene each pixel shows.

    For a grayscale picture drawn between 0 and RANGE_LIMIT_MM: a pixel's
    brightness gives the distance back to within 8 mm, and the ramp's zones
    are 50 mm apart.
    """
    assert (picture[:, :, 0] == picture[:, :, 1]).all() and (picture[:, :, 0] == picture[:, :, 2]).all()
    mm = (255 - picture[:, :, 0].astype(float)) * RANGE_LIMIT_MM / 255
    return np.rint((mm - RAMP_FIRST_MM) / RAMP_STEP_MM).astype(int)


async def ramp_in_grayscale(board, session):
    board.command("scene ramp")
    await session.must_set(auto_range=False, range_min=0, range_max=RANGE_LIMIT_MM, palette="grayscale")


def zones_on_console(board):
    """The `zones` command's table, as numbers; None where it prints ----."""
    row = r"(?: +(?:-?\d+|----)){8}\r"
    text = board.type("zones", until=rf"(?:{row}\n){{7}}{row}")
    rows = re.findall(r"^((?: +(?:-?\d+|----)){8})\r$", text, re.M)
    assert len(rows) == SIDE, text
    return [[None if cell == "----" else int(cell) for cell in row.split()] for row in rows]


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize("mirror", [False, True])
async def test_orientation(board, rotation, mirror):
    async with Listener() as listener, Session(board) as session:
        await session.subscribe(listener)
        await ramp_in_grayscale(board, session)
        await session.must_set(rotation=str(rotation), mirror=mirror)
        expected = turned(sensor_view(), rotation, mirror)
        assert (zones_shown(await listener.picture()) == expected).all()

    # The console shows the same picture, in millimetres.
    assert zones_on_console(board) == (RAMP_FIRST_MM + RAMP_STEP_MM * expected).tolist()


def test_orientation_is_what_the_names_say():
    """The expectation above, checked by hand at the corners.

    Unturned, the sensor's zone 0 is at the top right. A quarter turn
    clockwise carries the top right corner to the bottom right.
    """
    view = sensor_view()
    assert (view[0, 7], view[0, 0], view[7, 7], view[7, 0]) == (0, 7, 56, 63)
    assert turned(view, 90, False)[7, 7] == 0
    assert turned(view, 180, False)[7, 0] == 0
    assert turned(view, 270, False)[0, 0] == 0
    assert turned(view, 0, True)[0, 0] == 0
    assert turned(view, 90, True)[7, 0] == 0


async def test_four_by_four(board):
    async with Listener() as listener, Session(board) as session:
        await session.subscribe(listener)
        await ramp_in_grayscale(board, session)
        # All 64 zones are read once before the change, so that the 48 no
        # longer in use hold something a 4 x 4 frame must not show.
        assert (zones_shown(await listener.picture()) == sensor_view()).all()
        since = len(board.log)
        await session.must_set(resolution="4x4", rotation="90")
        board.wait_log(r"^sensor start 16 zones 15 Hz$", since)
        picture = await listener.picture()
        assert picture.shape == (SIDE, SIDE, 3)
        assert (zones_shown(picture) == turned(sensor_view(4), 90, False)).all()

        # Auto range goes by the sixteen zones in use. What is left beyond
        # them from the 8 x 8 frames (up to 3250 mm), and what the sensor's
        # buffer holds there (the harness puts 9999 mm), is not part of the
        # scene.
        await session.must_set(auto_range=True, rotation="0")
        await listener.picture()
        header = board.type("zones", until="Distances in mm")
        assert re.search(r"4x4 zones, .* Shown between 100 and 850 mm \(auto range\)", header)

        rate = await listener.rate(board, 2000)
        assert near(rate, RATE_8X8), rate
        since = len(board.log)
        await session.must_set(rate=RATE_4X4)
        board.wait_log(r"^sensor start 16 zones 60 Hz$", since)
        rate = await listener.rate(board, 2000)
        assert near(rate, RATE_4X4), rate


# Distances that land on a known place between the limits 0 and 2550 mm:
# 10 mm is one step of 255.
STEP_RANGE_MM = 2550


def set_levels(board, levels_by_zone):
    """Put each zone at the distance that is drawn `level` steps from far."""
    for zone, level in enumerate(levels_by_zone):
        board.command(f"zone {zone} {(255 - level) * 10} 5 1")


@pytest.mark.parametrize("name", ["ironbow", "heat", "grayscale", "arctic"])
async def test_palettes_are_those_of_the_thermal_source(board, name):
    """Stop for stop: the two sensors look alike on the same display."""
    levels = [zone * 4 + (zone % 4) for zone in range(PIXELS)]     # 0 to 255, every fourth and the last
    assert levels[0] == 0 and levels[-1] == 255
    set_levels(board, levels)
    async with Listener() as listener, Session(board) as session:
        await session.subscribe(listener)
        await session.must_set(auto_range=False, range_min=0, range_max=STEP_RANGE_MM, palette=name)
        picture = await listener.picture()
    view = sensor_view()
    for y in range(SIDE):
        for x in range(SIDE):
            level = levels[view[y, x]]
            wanted = palettes.PALETTES[name](level / 255)
            got = tuple(int(c) for c in picture[y, x])
            # The firmware works in integers, the Python in floats.
            assert max(abs(g - w) for g, w in zip(got, wanted)) <= 1, (name, level, got, wanted)
    # The ends are exact.
    far, near = palettes.PALETTES[name](0.0), palettes.PALETTES[name](1.0)
    assert tuple(picture[0, 7]) == far and tuple(picture[7, 0]) == near


async def test_rainbow(board):
    set_levels(board, [0] * 16 + [64] * 16 + [128] * 16 + [255] * 16)
    async with Listener() as listener, Session(board) as session:
        await session.subscribe(listener)
        await session.must_set(auto_range=False, range_min=0, range_max=STEP_RANGE_MM, palette="rainbow")
        picture = await listener.picture()
    rows = [tuple(int(c) for c in picture[y, 0]) for y in (0, 2, 4, 6)]
    assert rows[0] == (0, 0, 255)                   # far: blue
    assert rows[1][0] == 0 and rows[1][1] > 250 and rows[1][2] > 250    # cyan
    assert rows[2][1] == 255 and rows[2][0] < 5 and rows[2][2] < 5      # green
    assert rows[3] == (255, 0, 0)                   # near: red


async def test_near_is_bright_unless_inverted(board):
    async with Listener() as listener, Session(board) as session:
        await session.subscribe(listener)
        await session.must_set(auto_range=False, range_min=500, range_max=1500, palette="grayscale")
        for mm, shade in ((200, 255), (500, 255), (1000, 127), (1500, 0), (3900, 0)):
            board.command(f"scene flat {mm}")
            picture = await listener.picture()
            assert (picture == shade).all(), mm
        await session.must_set(invert=True)
        for mm, shade in ((500, 0), (1000, 128), (1500, 255)):
            board.command(f"scene flat {mm}")
            assert (await listener.picture() == shade).all(), mm


async def test_zones_without_a_target_count_as_far(board):
    """Only what the sensor rates fully valid (status 5 and 9) is a distance."""
    board.command("scene flat 500")
    cases = {0: (500, 5, 1, True), 1: (500, 9, 1, True), 2: (500, 5, 0, False),
             3: (500, 255, 0, False), 4: (500, 6, 1, False), 5: (500, 12, 1, False),
             6: (500, 0, 1, False), 7: (500, 13, 1, False), 8: (500, 4, 1, False),
             9: (500, 10, 1, False), 10: (-30, 5, 1, True), 11: (500, 5, 2, True)}
    for zone, (mm, status, targets, _) in cases.items():
        board.command(f"zone {zone} {mm} {status} {targets}")
    async with Listener() as listener, Session(board) as session:
        await session.subscribe(listener)
        await session.must_set(auto_range=False, range_min=0, range_max=1000, palette="grayscale")
        picture = await listener.picture()
        view = sensor_view()
        for zone, (mm, _, _, valid) in cases.items():
            y, x = np.argwhere(view == zone)[0]
            wanted = 0 if not valid else (255 if mm <= 0 else 127)
            assert picture[y, x, 0] == wanted, zone
        table = zones_on_console(board)
        assert table[0] == [None, None, None, None, None, None, 500, 500]
        assert table[1][4:] == [500, -30, None, None]

        # Inverted, far is the bright end, and no target is still far.
        await session.must_set(invert=True)
        picture = await listener.picture()
        assert picture[0, 5, 0] == 255 and picture[0, 7, 0] == 128


async def test_master_brightness(board):
    board.command("scene flat 300")
    async with Listener() as listener, Session(board) as session:
        await session.subscribe(listener)
        await session.must_set(auto_range=False, range_min=500, range_max=1500, palette="arctic",
                               invert=True)
        assert (await listener.picture() == (0, 0, 128)).all()      # arctic's first stop
        await session.must_set(master_brightness=0.5)
        assert (await listener.picture() == (0, 0, 64)).all()
        await session.must_set(master_brightness=0)
        assert (await listener.picture() == 0).all()
        await session.must_set(master_brightness=1, invert=False, palette="grayscale")
        assert (await listener.picture() == 255).all()


async def test_auto_range(board):
    """The colours fit the scene: out at once, back in slowly."""
    async with Listener() as listener, Session(board) as session:
        await session.subscribe(listener)
        await session.must_set(palette="grayscale")

        def limits():
            header = board.type("zones", until="Distances in mm")
            near, far = re.search(r"Shown between (-?\d+) and (-?\d+) mm \(auto range\)", header).groups()
            return int(near), int(far)

        # A flat wall: the limits are held 100 mm apart, so it is one colour
        # and not its own noise spread over the palette.
        assert (await listener.picture() == 255).all()
        assert limits() == (1000, 1100)

        # Something far away comes into one zone: the far limit goes to it at once.
        board.command("zone 0 3000 5 1")
        picture = await listener.picture()
        assert limits() == (1000, 3000)
        assert picture[0, 7, 0] == 0 and (picture[1:] == 255).all()

        # It leaves: the limit comes back in slowly. 30 frames, two seconds,
        # take it about a fifth of the way (1 - (127/128)^30).
        board.command("zone 0 1000 5 1")
        await listener.frames(30)
        near, far = limits()
        assert near == 1000 and 2300 < far < 2800, far

        # Something comes close: the near limit goes to it at once.
        board.command("zone 63 200 5 1")
        picture = await listener.picture()
        assert limits()[0] == 200
        assert picture[7, 0, 0] == 255 and picture[0, 0, 0] < 200

        # Nothing in view: the limits stay, everything is far, frames keep coming.
        board.command("scene empty")
        assert (await listener.picture() == 0).all()
        assert limits()[0] == 200
        await listener.frames(3)

        # Off and on again starts afresh from the scene as it is.
        board.command("scene flat 700")
        await session.must_set(auto_range=False)
        await session.must_set(auto_range=True)
        await listener.picture()
        assert limits() == (700, 800)


async def test_range_limits_are_kept_apart(board):
    """range_min at or above range_max is not an error: the picture is drawn
    with the far limit 100 mm beyond the near one."""
    async with Listener() as listener, Session(board) as session:
        await session.subscribe(listener)
        await session.must_set(auto_range=False, range_min=1500, range_max=500, palette="grayscale")
        board.command("scene flat 1550")
        assert (await listener.picture() == 127).all()
        header = board.type("zones", until="Distances in mm")
        assert "Shown between 1500 and 1600 mm." in header
        await session.must_set(range_min=RANGE_LIMIT_MM, range_max=RANGE_LIMIT_MM)
        board.command("scene flat 3950")
        assert (await listener.picture() == 127).all()


# ----------------------------------------------------------------------------
# The sensor going wrong
# ----------------------------------------------------------------------------

async def test_no_sensor(launch):
    board = launch(start="sensor absent", speed=20, wait=False)
    board.wait_console(r"Sensor: no answer at I2C address 0x29")
    async with Listener() as listener, Session(board) as session:
        # The device is there and says what is wrong.
        assert (await session.get("sensor_status"))["sensor_status"] == "not found"
        assert (await session.subscribe(listener))["status"] == "ok"
        board.sleep(5 * PROBE_MS)
        assert await listener.silent(board, 1000)

        # It goes on looking, quietly, and what it tried cost no memory.
        assert board.console.count("no answer at I2C address") == 1
        assert not board.logged(r"^sensor begin")
        assert board.driver_objects() == 0
        info = board.type("info", until="Type 'zones'")
        assert "Status: not found" in info
        assert "No frame yet. Sensor: not found" in board.type("zones", until="No frame yet")

        # Fast blink: on the network, no frames.
        assert blinks_at(board.led_blinks(4000)[1], BLINK_NO_SENSOR)

        # Connected at last: found, started, and the subscriber gets its frames.
        since = len(board.log)
        board.command("sensor present")
        board.wait_ranging(since)
        await listener.frames(3)
        assert (await session.get("sensor_status"))["sensor_status"] == "ranging 8x8 at 15 Hz"
        assert board.driver_objects() == 2

        # Steady: all is well.
        assert board.led_blinks(2000) == (LED_ON, 0)


async def test_sensor_that_will_not_start(launch):
    board = launch(start="sensor failbegin 3", speed=20, wait=False)
    board.wait_ranging(timeout=10.0)
    failures = re.findall(r"Sensor: did not start \(driver error 3, sensor says 66\)", board.console)
    assert len(failures) == 3
    assert len(board.logged(r"^sensor begin")) == 4
    # The library allocates at every start and keeps it: the firmware frees
    # what the start before left behind.
    assert board.driver_objects() == 2
    info = board.type("info", until="Type 'zones'")
    assert "Starts: 4" in info and "Status: ranging 8x8 at 15 Hz" in info


async def test_sensor_unplugged_and_back(launch):
    board = launch(speed=20)
    async with Listener() as listener, Session(board) as session:
        await session.subscribe(listener)
        await listener.frames(3)

        board.command("sensor absent")
        board.wait_console(r"Sensor: stopped answering")
        assert (await session.get("sensor_status"))["sensor_status"] == "stopped answering"
        assert await listener.silent(board, 2000)
        assert blinks_at(board.led_blinks(4000)[1], BLINK_NO_SENSOR)

        since = len(board.log)
        board.command("sensor present")
        board.wait_ranging(since)
        assert "sensor begin 0x29" in board.log[since:]
        await listener.frames(3)
        assert board.driver_objects() == 2
        assert "Stalls: 1  Starts: 2" in board.type("info", until="Type 'zones'")


async def test_sensor_that_stalls_is_started_again(launch):
    board = launch(speed=20)
    async with Listener() as listener, Session(board) as session:
        await session.subscribe(listener)
        await listener.frames(3)
        since = len(board.log)
        board.command("sensor stall")
        board.wait_console(r"Sensor: no frames, starting it again")
        board.wait_ranging(since)
        await listener.frames(3)
    # From scratch: its I2C interface off and on, then a start. It is not
    # asked to stop: a stop the sensor does not answer never returns.
    restart_log = board.log[since:]
    low = restart_log.index(f"pin {PIN_LPN} 0")
    assert low < restart_log.index(f"pin {PIN_LPN} 1") < restart_log.index("sensor begin 0x29")
    assert not board.logged(r"sensor stop", since)
    assert board.driver_objects() == 2


async def test_frames_that_cannot_be_read(board):
    async with Listener() as listener, Session(board) as session:
        await session.subscribe(listener)
        await listener.frames(2)
        board.command("sensor failread 3")
        await listener.frames(5)
    info = board.type("info", until="Type 'zones'")
    assert "Read errors: 3  Stalls: 0  Starts: 1" in info


async def test_without_the_int_wire(launch):
    """INT off: every frame is found by asking, and none is found late."""
    board = launch(start="int off")
    async with Listener() as listener, Session(board) as session:
        await session.subscribe(listener)
        await listener.frames(3)
        rate = await listener.rate(board, 3000)
        assert near(rate, RATE_8X8), rate
        info = board.type("info", until="Type 'zones'")
        assert re.search(r"Frames: \d+ \(0 by INT, \d+ by polling\)", info)
        assert "INT has not been seen: check the wire to D3. Polling instead." in info

        # The wire goes on: back to INT, and the hint goes.
        board.command("int on")
        await listener.frames(5)
        info = board.type("info", until="Type 'zones'")
        by_int = int(re.search(r"\((\d+) by INT", info).group(1))
        assert by_int >= 3
        assert "INT has not been seen" not in info
        rate = await listener.rate(board, 3000)
        assert near(rate, RATE_8X8), rate
        later = board.type("info", until="Type 'zones'")
        polled = [int(re.search(r"(\d+) by polling", text).group(1)) for text in (info, later)]
        assert polled[1] - polled[0] <= 2


async def test_four_wire_build(launch, four_wire_exe):
    """Built with -DTOF_INT_PIN=-1 -DTOF_LPN_PIN=-1: SDA, SCL and power only."""
    board = launch(program=four_wire_exe)
    assert not board.logged(rf"^(pinmode|pin) ({PIN_LPN}|{PIN_INT}) ")
    assert not board.logged(r"^interrupt")
    async with Listener() as listener, Session(board) as session:
        await session.subscribe(listener)
        rate = await listener.rate(board, 3000)
        assert near(rate, RATE_8X8), rate
    info = board.type("info", until="Type 'zones'")
    assert re.search(r"\(0 by INT, \d+ by polling\)", info)
    assert "INT has not been seen" not in info


async def test_watchdog_restarts_a_stuck_board(launch):
    """The sensor driver can wait for ever. The board then restarts, and after
    that leaves the sensor alone long enough to be reached and to say so."""
    board = launch(speed=40)
    board.command("sensor hang")
    board.command("sensor stall")       # in four seconds the firmware starts it again
    assert board.wait_exit(timeout=10.0) == EXIT_WATCHDOG
    assert board.log[-2:] == ["sensor hangs", "watchdog fired"]

    again = launch(nvs=board.nvs, reset_reason="wdt", speed=40, wait=False)
    assert again.port
    again.wait_console(r"Last restart: watchdog: loop\(\) had stopped, most likely in the sensor driver")
    async with Session(again) as session:
        status = (await session.get("sensor_status"))["sensor_status"]
        assert status == "left alone for a while: the watchdog restarted the board"
        again.sleep(20000)
        assert not again.logged(r"^sensor begin")
        assert (await session.get("palette"))["palette"] == "ironbow"

    again.wait_ranging(timeout=10.0)
    uptime = int(re.search(r"Uptime: (\d+) sec", again.type("info", until="Type 'zones'")).group(1))
    assert AFTER_WATCHDOG_S <= uptime <= AFTER_WATCHDOG_S + 10


async def test_a_reboot_asked_for_does_not_hold_the_sensor_off(launch):
    board = launch(reset_reason="sw")
    assert "Last restart: reboot asked for" in board.console


@pytest.mark.parametrize("reset_reason, said", [
    (None, "power-on (reason 1, chip code 0x01)"),
    ("sw", "reboot asked for (reason 3, chip code 0x0C)"),
    ("int_wdt", "interrupt watchdog: interrupts were held off too long (reason 5, chip code 0x08)"),
    ("rtc_wdt", "a watchdog of the chip's own, not loop()'s (reason 7, chip code 0x09)"),
    ("unknown", "not identified (reason 0, chip code 0x13)"),
])
def test_the_last_restart_is_told_apart(launch, reset_reason, said):
    """On 2026-12-03 the board restarted with nobody watching and said "Last
    restart: other", which six different causes shared. Each cause the core
    reports now has its words, and every one its numbers: the core's reason
    and the chip's own code, which tells apart what the core does not."""
    board = launch(reset_reason=reset_reason)
    assert f"Last restart: {said}\r\n" in board.console
    assert f"Last restart: {said}\r\n" in board.type("info", until="Type 'zones'")


# ----------------------------------------------------------------------------
# The network going wrong
# ----------------------------------------------------------------------------

async def test_wifi_lost_and_found(launch):
    board = launch(speed=20)
    async with Listener() as listener:
        session = Session(board)
        await session.client.connect()
        await session.subscribe(listener)
        await listener.frames(3)

        lost = len(board.console)
        board.command("wifi down")
        board.wait_console(r"WiFi: Disconnected", lost)
        assert await listener.silent(board, 2000)
        # Slow blink: no network.
        assert blinks_at(board.led_blinks(10000)[1], BLINK_NO_WIFI)
        await session.client.close()

        # It tries again by itself, and gets there when the network is back.
        board.wait_console(r"WiFi: Attempting reconnection\.\.\.", lost)
        found = len(board.console)
        board.command("wifi up")
        board.wait_console(r"WiFi: Connected!", found)

        # The stream went with the connection; a new subscription works.
        assert await listener.silent(board, 1000)
        async with Session(board) as session:
            assert (await session.subscribe(listener))["status"] == "ok"
            await listener.frames(3)


async def test_connections_are_watched_for_vanished_peers(board):
    """TCP keep-alive: a controller that lost power is noticed, and its stream ends."""
    since = len(board.log)
    async with Session(board) as session:
        await session.get("rate")
    wanted = [(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1), (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),
              (socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 10), (socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 5),
              (socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)]
    for level, option, value in wanted:
        assert f"sockopt level={level} option={option} value={value} ok" in board.log[since:]


async def test_more_connections_than_it_holds(board):
    held = []
    try:
        for number in range(MAX_TCP_CLIENTS):
            reader, writer = await raw_connection(board)
            held.append((reader, writer))
            writer.write(b'{"type":"control_get","seq":%d,"ids":["rate"]}\n' % number)
            assert json.loads(await asyncio.wait_for(reader.readline(), 3.0))["seq"] == number

        # One more is turned away: closed, not left hanging.
        reader, writer = await raw_connection(board)
        assert await asyncio.wait_for(reader.read(100), 3.0) == b""
        writer.close()
        board.wait_console(r"WiFi: Max clients reached, rejecting connection")

        # Those it holds still work, and a place that comes free is given out.
        reader, writer = held[3]
        writer.write(b'{"type":"control_get","seq":77,"ids":["rate"]}\n')
        assert json.loads(await asyncio.wait_for(reader.readline(), 3.0))["seq"] == 77
        held[0][1].close()
        await held[0][1].wait_closed()
        board.wait_console(r"WiFi: Client 0 disconnected")
        async with Session(board) as session:
            assert (await session.get("rate"))["rate"] == RATE_8X8
    finally:
        for _, writer in held:
            writer.close()


# ----------------------------------------------------------------------------
# The controller itself
# ----------------------------------------------------------------------------

class StandInSink:
    """An 8 x 8 sink: says yes to the controller's stream set-up and keeps the
    frames it is sent."""

    REPLIES = {"capability_request": "capability_response", "stream_setup": "stream_setup_response",
               "stream_control": "stream_control_response", "control_get": "control_get_response"}

    def __init__(self):
        self.frames = Listener()
        self.requests = []
        self._writers = []

    async def __aenter__(self):
        await self.frames.__aenter__()
        self._server = await asyncio.start_server(self._serve, HOST, 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self._server.close()
        for writer in self._writers:
            writer.close()
        await self.frames.__aexit__(*exc)

    async def _serve(self, reader, writer):
        self._writers.append(writer)
        while line := await reader.readline():
            request = json.loads(line)
            self.requests.append(request["type"])
            reply = {"type": self.REPLIES[request["type"]], "seq": request["seq"], "status": "ok",
                     "stream_id": "panel-1", "udp_port": self.frames.port,
                     "device": {"name": "Panel"}, "values": {}}
            writer.write(json.dumps(reply).encode() + b"\n")
            await writer.drain()


async def test_the_controller_routes_it_to_a_sink(board):
    """Not libltp driven by this test, but the controller's own Controller and
    RoutingEngine: from what discovery hands over to frames at a sink."""
    records = advertised(board)
    board.command("scene ramp")
    controller = Controller()
    async with StandInSink() as sink:
        # What the mDNS browser hands the controller, made of the records the
        # firmware advertises.
        controller._on_device_discovered(DiscoveredDevice(
            name="vl53l5cx-tof", service_type=SERVICE_TYPE_SOURCE, host=HOST, port=board.port,
            device_id=uuid.UUID(records["id"]), display_name=records["name"],
            description=records["desc"], properties=records, addresses=[HOST]), True)
        controller._on_device_discovered(DiscoveredDevice(
            name="panel", service_type=SERVICE_TYPE_SINK, host=HOST, port=sink.port,
            device_id=uuid.uuid4(), display_name="Panel", description="",
            properties={"dim": "8x8"}, addresses=[HOST]), True)
        source = controller.get_source(records["id"])
        panel = controller.get_sink("panel")
        async with asyncio.timeout(5.0):
            while not source.control_values:
                await asyncio.sleep(0.02)

        # What the Sources page is made from.
        assert source.name == DEFAULT_NAME
        assert source.capabilities["firmware_name"] == "ltp-tof-source"
        assert [control["id"] for control in source.controls] == list(DEFAULTS) + ["sensor_status"]
        assert source.control_values == {**DEFAULTS, "sensor_status": "ranging 8x8 at 15 Hz"}

        # A control set from that page, and one the device refuses.
        assert await controller.set_device_control(source, "palette", "grayscale")
        assert await controller.set_device_control(source, "auto_range", False)
        assert await controller.set_device_control(source, "range_max", RANGE_LIMIT_MM)
        assert not await controller.set_device_control(source, "rate", 30)
        assert source.control_values["rate"] == RATE_8X8

        engine = RoutingEngine(controller)
        route = engine.create_route("tof to panel", source.id, panel.id)
        await engine.start()
        try:
            # The picture arrives at the sink as the device drew it.
            picture = await sink.frames.picture()
            assert route.status == RouteStatus.CONNECTED and route.error_message is None
            assert (zones_shown(picture) == sensor_view()).all()
            assert route._frames_routed >= 3
            assert sink.requests.count("stream_setup") == 1
            assert re.search(r"running, \d+ sent, 0 failed", board.type("info", until="Type 'zones'"))
        finally:
            await engine.stop()

        # The route ended: the device was told, and has stopped sending.
        assert "No subscribers" in board.type("info", until="Type 'zones'")
        assert await sink.frames.silent(board, 1000)


async def test_a_route_gets_its_picture_back_after_the_board_restarts(launch):
    """Seen on the board on 2026-12-03: it had restarted, its `info` said "No
    subscribers", and the controller's route to the sink was still shown as
    active with nothing arriving. The board forgets its subscribers when it
    restarts, and is back before discovery can miss it: the controller has to
    notice by the connection it subscribed on, and subscribe again."""
    board = launch()
    records = advertised(board)
    controller = Controller()
    async with StandInSink() as sink:
        controller._on_device_discovered(DiscoveredDevice(
            name="vl53l5cx-tof", service_type=SERVICE_TYPE_SOURCE, host=HOST, port=board.port,
            device_id=uuid.UUID(records["id"]), display_name=records["name"],
            description=records["desc"], properties=records, addresses=[HOST]), True)
        controller._on_device_discovered(DiscoveredDevice(
            name="panel", service_type=SERVICE_TYPE_SINK, host=HOST, port=sink.port,
            device_id=uuid.uuid4(), display_name="Panel", description="",
            properties={"dim": "8x8"}, addresses=[HOST]), True)
        source = controller.get_source(records["id"])
        async with asyncio.timeout(5.0):
            while not source.control_values:
                await asyncio.sleep(0.02)
        # A picture that can be read back as zones (see zones_shown).
        assert await controller.set_device_control(source, "palette", "grayscale")
        assert await controller.set_device_control(source, "auto_range", False)
        assert await controller.set_device_control(source, "range_max", RANGE_LIMIT_MM)

        engine = RoutingEngine(controller)
        route = engine.create_route("tof to panel", source.id, controller.get_sink("panel").id)
        await engine.start()
        try:
            await sink.frames.picture()
            assert route.status == RouteStatus.CONNECTED

            board.type("reboot")
            assert board.wait_exit() == EXIT_RESTART
            again = launch(nvs=board.nvs, reset_reason="sw", tcp_port=board.port, start="scene ramp")
            assert "No subscribers" in again.type("info", until="Type 'zones'")

            # The route's watch loop comes round every second and its first
            # new attempt follows 2 s later.
            async with asyncio.timeout(10.0):
                while "running," not in again.type("info", until="Type 'zones'"):
                    await asyncio.sleep(0.2)
            picture = await sink.frames.picture()
            assert (zones_shown(picture) == sensor_view()).all()
            assert route.status == RouteStatus.CONNECTED and route.error_message is None
            assert re.search(r"running, \d+ sent, 0 failed", again.type("info", until="Type 'zones'"))
        finally:
            await engine.stop()


# ----------------------------------------------------------------------------
# The USB console
# ----------------------------------------------------------------------------

def console_text(value):
    """A control's value as the console prints it."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return f"{value:g}" if isinstance(value, float) else str(value)


def console_set(board, control, value):
    """`set` at the console; waits for the control's line with the new value."""
    return board.type(f"set {control} {value}", until=rf"(?m)^  {control} +{re.escape(value)} ")


def test_console_commands(board):
    text = board.type("help", until="help +- Show this help")
    for command in ("wifi", "name", "info", "zones", "controls", "get", "set", "save", "reset", "reboot"):
        assert re.search(rf"^  {command}\b", text, re.M), command

    text = board.type("controls", until="sensor_status")
    for control_id, value in DEFAULTS.items():
        assert re.search(rf"^  {control_id} +{re.escape(console_text(value))} ", text, re.M), control_id

    text = board.type("get rate", until="1 to 15 Hz")
    assert re.search(r"^  rate +15 ", text, re.M)
    text = board.type("get palette", until="rainbow +Rainbow")
    assert re.search(r"^      heat +Heat\r$", text, re.M)

    assert "Unknown command: frobnicate" in board.type("frobnicate", until="Type 'help'")
    assert "Usage: set <control> <value>" in board.type("set palette", until="Usage")
    assert "Unknown control: colour" in board.type("set colour red", until="Unknown control")
    assert "Usage: get <control>" in board.type("get nothing", until="Usage")


async def test_console_set_is_the_same_as_the_network(board):
    since = len(board.log)
    console_set(board, "palette", "heat")
    board.type("set mirror on", until=r"(?m)^  mirror +true ")
    console_set(board, "resolution", "4x4")
    console_set(board, "rate", "60")
    board.wait_log(r"^sensor start 16 zones 60 Hz$", since)
    async with Session(board) as session:
        values = await session.get("palette", "mirror", "resolution", "rate")
    assert values == {"palette": "heat", "mirror": True, "resolution": "4x4", "rate": 60}

    # Checked the same way, too.
    console_set(board, "resolution", "8x8")
    text = board.type("set rate 30", until="Not set")
    assert "Not set: 8x8 ranges at 15 Hz at most; set resolution to 4x4 for up to 60" in text
    assert "Not set: sensor_status is read-only" in board.type("set sensor_status ok", until="Not set")
    assert "Not set: purple is not one of the options of palette" in board.type(
        "set palette purple", until="Not set")


async def test_name(launch):
    board = launch()
    since = len(board.log)
    text = board.type("name  Hall of Mirrors #2 ", until="The mDNS host name follows")
    assert "Device name set to: Hall of Mirrors #2" in text
    assert "mdns txt _ltp-source._tcp name=Hall of Mirrors #2" in board.log[since:]
    async with Session(board) as session:
        assert (await session.capability())["name"] == "Hall of Mirrors #2"
    assert "Current name: Hall of Mirrors #2" in board.type("name", until="Current name")

    # Too long a name is cut, not refused; nothing printable is refused.
    board.type("name " + "x" * 40, until="Device name set to: " + "x" * 31 + "\r")
    assert "Name not set" in board.type("name \x01\x02", until="Name not set")
    board.type("name Hall of Mirrors #2", until="The mDNS host name follows")

    # Kept, and after a restart the host name is made from it.
    again = restart(launch, board)
    assert "wifi hostname hall-of-mirrors-2" in again.log
    assert "mdns begin hall-of-mirrors-2" in again.log
    assert advertised(again)["name"] == "Hall of Mirrors #2"


# ----------------------------------------------------------------------------
# Settings kept in flash
# ----------------------------------------------------------------------------

async def test_settings_are_saved_once_they_stop_changing(launch):
    board = launch()
    saved = len(board.console)
    since = len(board.log)
    async with Session(board) as session:
        # A slider being dragged: a change every 200 ms for two seconds.
        for step in range(10):
            await session.must_set(master_brightness=round(0.1 * step, 1), palette="heat")
            board.sleep(200)
        assert "Settings saved" not in board.console[saved:]
        assert not board.logged(r"^nvs saved", since)
        board.wait_console(r"Settings saved", saved)
        board.sleep(2 * SAVE_DELAY_MS)
        assert board.console[saved:].count("Settings saved") == 1

        # Asking is no reason to write.
        await session.get()
        await session.capability()
        board.sleep(2 * SAVE_DELAY_MS)
        assert board.console[saved:].count("Settings saved") == 1

    again = restart(launch, board)
    async with Session(again) as session:
        assert await session.get("master_brightness", "palette") == {"master_brightness": 0.9,
                                                                    "palette": "heat"}


async def test_reboot_keeps_a_change_not_yet_saved(launch):
    board = launch()
    async with Session(board) as session:
        await session.must_set(resolution="4x4", rate=45, target_order="closest", sharpener=30,
                               rotation="270", mirror=True, invert=True, auto_range=False,
                               range_min=300, range_max=1200, palette="rainbow",
                               master_brightness=0.25)
        wanted = await session.get()
    mark = len(board.console)
    again = restart(launch, board)
    assert board.console.index("Settings saved", mark) < board.console.index("Rebooting...", mark)

    # Everything is back, and the sensor is set up from it.
    assert again.log.index("sensor resolution 16") < again.log.index("sensor rate 45")
    assert "sensor sharpener 30" in again.log and "sensor order closest" in again.log
    async with Session(again) as session:
        assert await session.get() == {**wanted, "sensor_status": "ranging 4x4 at 45 Hz"}
        assert advertised(again)["rate"] == "45"


async def test_reset(launch):
    board = launch()
    board.type("name Stairwell", until="The mDNS host name follows")
    async with Session(board) as session:
        await session.must_set(resolution="4x4", rate=60, palette="heat", auto_range=False)
        since = len(board.log)
        board.type("reset", until="Picture and sensor settings reset to defaults")
        board.wait_log(r"^sensor start 64 zones 15 Hz$", since)
        assert await session.get() == {**DEFAULTS, "sensor_status": "ranging 8x8 at 15 Hz"}
        assert advertised(board)["rate"] == "15"

    # The name and WiFi are not part of it: it comes back on the network as before.
    again = restart(launch, board)
    assert advertised(again)["name"] == "Stairwell"
    async with Session(again) as session:
        assert await session.get() == {**DEFAULTS, "sensor_status": "ranging 8x8 at 15 Hz"}


# The stand-in for flash keeps (key length, value length, key, value) records.
def read_store(raw):
    entries, at = {}, 0
    while at < len(raw):
        key_length, value_length = struct.unpack_from("<II", raw, at)
        at += 8
        key = raw[at:at + key_length].decode()
        at += key_length
        entries[key] = raw[at:at + value_length]
        at += value_length
    return entries


def write_store(entries):
    return b"".join(struct.pack("<II", len(key), len(value)) + key.encode() + value
                    for key, value in sorted(entries.items()))


# struct TofSettings as this compiler lays it out: magic, version, name, then
# palette, invert, autoRange, rangeMin, rangeMax, rotation, mirror, brightness,
# zones per side, rate, sharpener, target order, and a byte of padding.
SETTINGS = struct.Struct("<HB32sBBBHHBBBBBBBx")


async def stored_settings(launch):
    """What a board that has saved once keeps under "tof"."""
    board = launch()
    board.type("save", until="Settings saved")
    board.type("reboot")
    assert board.wait_exit() == EXIT_RESTART
    entries = read_store(board.nvs.read_bytes())
    assert set(entries) == {"ssid", "password", "tof"}
    assert entries["ssid"] == b"testnet\0" and entries["password"] == b"pass word\0"
    fields = list(SETTINGS.unpack(entries["tof"]))
    assert fields[2].rstrip(b"\0") == DEFAULT_NAME.encode()        # the layout is as assumed
    assert fields[3:] == [0, 0, 1, 0, 2000, 0, 0, 100, 8, 15, DEFAULTS["sharpener"], 1]
    return board, entries, fields


async def test_stored_settings_out_of_range_are_brought_in(launch):
    board, entries, fields = await stored_settings(launch)
    # palette 99, rotation 7, brightness 250 %, 5 zones a side, 200 Hz, sharpener 150, order 9
    fields[3:] = [99, 1, 1, 9000, 9000, 7, 1, 250, 5, 200, 150, 9]
    entries["tof"] = SETTINGS.pack(*fields)
    board.nvs.write_bytes(write_store(entries))

    again = launch(nvs=board.nvs)
    assert "sensor start 64 zones 15 Hz" in again.log
    assert not again.logged(r"refuse")
    async with Listener() as listener, Session(again) as session:
        assert await session.get() == {
            "palette": "ironbow", "auto_range": True, "range_min": 4000, "range_max": 4000,
            "invert": True, "master_brightness": 1.0, "rotation": "270", "mirror": True,
            "resolution": "8x8", "rate": 15, "sharpener": 99, "target_order": "strongest",
            "sensor_status": "ranging 8x8 at 15 Hz"}
        await session.subscribe(listener)
        await listener.frames(3)


async def test_stored_settings_that_are_not_ours_are_dropped(launch):
    board, entries, fields = await stored_settings(launch)
    for damage in ("magic", "version", "short"):
        changed = list(fields)
        changed[3] = 2                      # grayscale: would show if the blob were taken
        if damage == "magic":
            changed[0] ^= 0x0100
        elif damage == "version":
            changed[1] += 1
        blob = SETTINGS.pack(*changed)
        entries["tof"] = blob[:-4] if damage == "short" else blob
        board.nvs.write_bytes(write_store(entries))
        again = launch(nvs=board.nvs)
        async with Session(again) as session:
            assert await session.get() == {**DEFAULTS, "sensor_status": "ranging 8x8 at 15 Hz"}, damage
        assert "wifi begin testnet" in again.log        # WiFi is kept apart, and stays


# ----------------------------------------------------------------------------
# A long time running
# ----------------------------------------------------------------------------

async def test_the_clock_wrapping_round(launch):
    """millis() goes back to 0 after 49.7 days. Nothing notices."""
    wrap_s = 2 ** 32 // 1000
    board = launch(clock_start=2 ** 32 - 8000)

    def uptime():
        return int(re.search(r"Uptime: (\d+) sec", board.type("info", until="Type 'zones'")).group(1))

    async with Listener() as listener, Session(board) as session:
        await session.subscribe(listener)
        await listener.frames(2)
        assert uptime() >= wrap_s - 8

        # A change within three seconds of the wrap: its save falls after it.
        while True:
            now = uptime()
            assert now >= wrap_s - 8, "the clock wrapped before the test was ready for it"
            if now >= wrap_s - 2:
                break
            await asyncio.sleep(0.02)
        saved = len(board.console)
        await session.must_set(palette="heat")
        board.wait_console(r"Settings saved", saved)
        assert uptime() < 60

        # Frames came all the way through, at the sensor's rate, and go on.
        rate = await listener.rate(board, 3000)
        assert near(rate, RATE_8X8), rate
        sequences = [packet.sequence for packet in listener.packets]
        assert sequences == list(range(1, len(sequences) + 1))
        assert len(sequences) >= 0.75 * RATE_8X8 * 8

        assert board.led_blinks(1000) == (LED_ON, 0)

    info = board.type("info", until="Type 'zones'")
    assert "Read errors: 0  Stalls: 0  Starts: 1" in info
    assert "no frames" not in board.console and "stopped answering" not in board.console
