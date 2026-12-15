"""A serial device that generates its own patterns (ltp_stream_serial firmware)
says so with CAPS_NO_PIXEL_INPUT. The host must then leave pixel data out:
the device would only drop it, and on a UART board a stream of frames it
cannot use crowds out the control commands it can.

The Teensy 4.0 build of that firmware can change its mind while it runs: its
frame_buffer control switches pixel input on and off. The sink therefore asks
the device again whenever a stream is set up, instead of going by what it was
told when it connected.
"""

from types import SimpleNamespace

import numpy as np

from libltp import Message, MessageType
from ltp_serial_cli.device import DeviceInfo
from ltp_serial_cli.exceptions import LtpTimeoutError
from ltp_serial_cli.protocol import (
    CAPS_BRIGHTNESS,
    CAPS_EEPROM,
    CAPS_EXTENDED,
    CAPS_NO_PIXEL_INPUT,
    CAPS_PIXEL_READBACK,
)
from ltp_serial_sink.sink import SerialSink, SerialSinkConfig
from ltp_serial_sink.v2_renderer import V2Renderer, V2RendererConfig

# What ltp_stream_serial reports in HELLO and INFO_ALL.
PATTERN_ONLY = DeviceInfo(
    total_pixels=8,
    capabilities1=CAPS_BRIGHTNESS | CAPS_EXTENDED,
    capabilities2=CAPS_PIXEL_READBACK | CAPS_EEPROM | CAPS_NO_PIXEL_INPUT,
)
# What a buffered sketch such as ltp_328p_dual reports.
ORDINARY = DeviceInfo(
    total_pixels=8,
    capabilities1=CAPS_BRIGHTNESS | CAPS_EXTENDED,
    capabilities2=CAPS_PIXEL_READBACK | CAPS_EEPROM,
)


class FakeDevice:
    """Records the pixel commands a renderer sends."""

    is_connected = True

    def __init__(self, info_now=None):
        self.calls = []
        self.info_now = info_now  # what the device answers if asked again
        self.closed = False

    def refresh_info(self):
        self.calls.append("refresh_info")
        if self.info_now is None:
            raise LtpTimeoutError("no answer")
        return self.info_now

    def close(self):
        self.closed = True

    def set_pixels(self, data):
        self.calls.append("set_pixels")

    def fill(self, r, g, b):
        self.calls.append("fill")

    def show(self):
        self.calls.append("show")


def _renderer(info, info_now=None):
    renderer = V2Renderer(V2RendererConfig(port="/dev/fake", auto_show=False))
    renderer._device = FakeDevice(info_now)
    renderer._connected = True
    renderer._device_info = info
    return renderer


class TestCapabilityFlag:
    def test_ordinary_device_accepts_pixels(self):
        assert ORDINARY.accepts_pixels
        assert DeviceInfo().accepts_pixels

    def test_pattern_only_device_does_not(self):
        assert not PATTERN_ONLY.accepts_pixels

    def test_flag_counts_only_with_the_extended_byte(self):
        # Without CAPS_EXTENDED the second capability byte is not sent, so
        # whatever sits there means nothing.
        assert DeviceInfo(capabilities1=CAPS_BRIGHTNESS,
                          capabilities2=CAPS_NO_PIXEL_INPUT).accepts_pixels


class TestRenderer:
    frame = np.full((8, 3), 200, dtype=np.uint8)

    def test_frames_go_to_an_ordinary_device(self):
        renderer = _renderer(ORDINARY)
        assert renderer.render(self.frame) == 24
        assert renderer.fill(1, 2, 3)
        assert renderer.show()
        assert renderer._device.calls == ["set_pixels", "show", "fill", "show", "show"]

    def test_nothing_is_sent_to_a_pattern_only_device(self):
        renderer = _renderer(PATTERN_ONLY)
        assert renderer.render(self.frame) == 0
        assert not renderer.fill(1, 2, 3)
        assert not renderer.show()
        assert renderer._device.calls == []

    def test_accepts_pixels_before_any_device_is_known(self):
        renderer = V2Renderer(V2RendererConfig(port="/dev/fake"))
        assert renderer.accepts_pixels
        assert not renderer.refresh_device_info(), "and there is nobody to ask"

    def test_asking_again_finds_pixel_input_switched_on(self):
        # frame_buffer was switched on after the sink connected.
        renderer = _renderer(PATTERN_ONLY, info_now=ORDINARY)
        assert renderer.render(self.frame) == 0
        assert renderer.refresh_device_info()
        assert renderer.accepts_pixels
        assert renderer.render(self.frame) == 24
        assert renderer._device.calls == ["refresh_info", "set_pixels", "show"]

    def test_asking_again_finds_pixel_input_switched_off(self):
        renderer = _renderer(ORDINARY, info_now=PATTERN_ONLY)
        assert renderer.refresh_device_info()
        assert not renderer.accepts_pixels
        assert renderer.render(self.frame) == 0

    def test_no_answer_keeps_what_was_known_and_drops_the_device(self):
        renderer = _renderer(PATTERN_ONLY)
        device = renderer._device
        assert not renderer.refresh_device_info()
        assert not renderer.accepts_pixels
        assert device.closed and not renderer.is_connected()


class FakeRenderer:
    """Just enough of V2Renderer for SerialSink's message handlers."""

    def __init__(self, accepts_pixels):
        self.accepts_pixels = accepts_pixels
        self.device_info = SimpleNamespace(device_name="LTP-Stream-328P", firmware_version="1.0")
        self.build_info = None
        self.controls = {}
        self.inputs = {}

    def is_connected(self):
        return True

    def get_control(self, ctrl_id):
        return None

    def set_input_event_callback(self, cb):
        pass


class SwitchableRenderer(FakeRenderer):
    """A device whose answer, if asked again, differs from what was known."""

    def __init__(self, known, now):
        super().__init__(known)
        self.now = now
        self.asked = 0

    def refresh_device_info(self):
        self.asked += 1
        self.accepts_pixels = self.now
        return True


def _sink(accepts_pixels, renderer=None):
    config = SerialSinkConfig(name="Sink", port="/dev/fake", pixels=8)
    sink = SerialSink(config, renderer=renderer or FakeRenderer(accepts_pixels))
    sink._setup_device_controls()
    return sink


class TestSink:
    def test_stream_setup_is_refused_for_a_pattern_only_device(self):
        reply = _sink(accepts_pixels=False)._handle_stream_setup(
            Message(MessageType.STREAM_SETUP, 7))
        assert reply.type == MessageType.STREAM_SETUP_RESPONSE
        assert reply.seq == 7
        # The controller treats any status but "ok" as a failed route.
        assert reply.data["status"] == "error"
        assert reply.data["error"] == "NOT_SUPPORTED"
        assert "udp_port" not in reply.data

    def test_stream_setup_still_works_for_an_ordinary_device(self):
        reply = _sink(accepts_pixels=True)._handle_stream_setup(
            Message(MessageType.STREAM_SETUP, 8))
        assert reply.data["status"] == "ok"

    def test_capabilities_say_there_is_no_pixel_input(self):
        device = _sink(accepts_pixels=False)._handle_capability_request(
            Message(MessageType.CAPABILITY_REQUEST, 1)).data["device"]
        assert device["pixel_input"] is False

    def test_capabilities_unchanged_for_an_ordinary_device(self):
        device = _sink(accepts_pixels=True)._handle_capability_request(
            Message(MessageType.CAPABILITY_REQUEST, 1)).data["device"]
        assert "pixel_input" not in device

    def test_stream_setup_asks_the_device_again(self):
        # frame_buffer switched on since the sink connected: no restart needed.
        renderer = SwitchableRenderer(known=False, now=True)
        sink = _sink(False, renderer)
        reply = sink._handle_stream_setup(Message(MessageType.STREAM_SETUP, 9))
        assert renderer.asked == 1
        assert reply.data["status"] == "ok"
        device = sink._handle_capability_request(
            Message(MessageType.CAPABILITY_REQUEST, 2)).data["device"]
        assert "pixel_input" not in device

    def test_stream_setup_is_refused_once_pixel_input_is_switched_off(self):
        renderer = SwitchableRenderer(known=True, now=False)
        reply = _sink(True, renderer)._handle_stream_setup(Message(MessageType.STREAM_SETUP, 10))
        assert renderer.asked == 1
        assert reply.data["status"] == "error"
        assert reply.data["error"] == "NOT_SUPPORTED"

    def test_stream_setup_without_a_renderer(self):
        sink = SerialSink(SerialSinkConfig(name="Sink", port="/dev/fake", pixels=8))
        sink._renderer = None
        assert sink._handle_stream_setup(Message(MessageType.STREAM_SETUP, 11)).data["status"] == "ok"


# --- switching pixel input on for a stream --------------------------------------
#
# The owner, 2026-12-11, on a route refused while frame_buffer was off: "Was
# it not to autoswitch to buffer?" - and then: "yes, switch back off when the
# route stops". The sink switches frame_buffer on at stream setup and off
# again when the last stream stops, but only if it was the one that switched
# it on.

FRAME_BUFFER_ID = 24  # FXC_ID_FRAME_BUFFER in ltp_fx_controls.h


class FrameBufferDevice(FakeRenderer):
    """ltp_stream_serial on a Teensy 4.0 as the sink sees it through its
    renderer: a frame_buffer control, and pixel input only while it is on."""

    def __init__(self, on=False, refuses=False):
        super().__init__(accepts_pixels=on)
        from ltp_serial_sink.v2_renderer import DeviceControl

        self.controls = {FRAME_BUFFER_ID: DeviceControl(
            id=FRAME_BUFFER_ID, name="frame_buffer", control_type="bool")}
        self.on = on
        self.refuses = refuses   # the firmware's answer to "on": NAK (too many LEDs, not WS2812)
        self.sets = []           # values the sink set, in order
        self.closed = False

    def get_control(self, ctrl_id):
        return int(self.on) if ctrl_id == FRAME_BUFFER_ID else None

    def set_control(self, ctrl_id, value):
        assert ctrl_id == FRAME_BUFFER_ID
        if value and self.refuses:
            return False
        self.sets.append(value)
        self.on = bool(value)
        return True

    def refresh_device_info(self):
        self.accepts_pixels = self.on
        return True

    def restart(self):
        """Power cycle: it comes up with the stored mode, off."""
        self.on = False
        self.accepts_pixels = False

    def clear(self):
        pass

    def close(self):
        self.closed = True


def _setup(sink, seq=1):
    return sink._handle_stream_setup(Message(MessageType.STREAM_SETUP, seq)).data


def _stop(sink, stream_id, seq=2):
    return sink._handle_stream_control(Message(
        MessageType.STREAM_CONTROL, seq, stream_id=stream_id, action="stop")).data


class TestFrameBufferSwitching:
    def test_stream_setup_switches_it_on(self):
        device = FrameBufferDevice(on=False)
        sink = _sink(False, device)
        reply = _setup(sink)
        assert reply["status"] == "ok"
        assert device.sets == [1] and device.accepts_pixels
        assert sink._controls.get_value("frame_buffer") is True  # the Sinks page shows it

    def test_the_last_stream_stopping_switches_it_back_off(self):
        device = FrameBufferDevice(on=False)
        sink = _sink(False, device)
        stream = _setup(sink)["stream_id"]
        _stop(sink, stream)
        assert device.sets == [1, 0]
        assert not device.accepts_pixels
        assert sink._controls.get_value("frame_buffer") is False

    def test_it_stays_on_while_another_stream_runs(self):
        device = FrameBufferDevice(on=False)
        sink = _sink(False, device)
        first = _setup(sink, 1)["stream_id"]
        second = _setup(sink, 2)["stream_id"]
        assert device.sets == [1], "switched once"
        _stop(sink, first, 3)
        assert device.on
        _stop(sink, second, 4)
        assert device.sets == [1, 0]

    def test_on_already_is_left_on(self):
        # Switched on by hand before the route: the owner's setting stands.
        device = FrameBufferDevice(on=True)
        sink = _sink(True, device)
        stream = _setup(sink)["stream_id"]
        _stop(sink, stream)
        assert device.sets == [] and device.on

    def test_a_refusal_refuses_the_stream_and_says_why(self):
        device = FrameBufferDevice(on=False, refuses=True)
        sink = _sink(False, device)
        reply = _setup(sink)
        assert reply["status"] == "error"
        assert reply["error"] == "NOT_SUPPORTED"
        assert "frame_buffer" in reply["message"]
        assert not sink._pixel_input_switched_on
        assert not sink._stream_manager.active_streams

    def test_set_by_hand_during_the_stream_is_left_alone(self):
        device = FrameBufferDevice(on=False)
        sink = _sink(False, device)
        stream = _setup(sink)["stream_id"]
        sink._handle_control_set(Message(MessageType.CONTROL_SET, 5, values={"frame_buffer": True}))
        _stop(sink, stream)
        assert device.on, "the owner set it, so the owner switches it off"

    def test_a_device_restart_during_the_stream_switches_it_on_again(self):
        device = FrameBufferDevice(on=False)
        sink = _sink(False, device)
        stream = _setup(sink)["stream_id"]
        device.restart()
        sink._on_device_reset()
        assert device.on and device.accepts_pixels
        _stop(sink, stream)
        assert not device.on

    def test_a_restart_after_the_streams_changes_nothing(self):
        device = FrameBufferDevice(on=False)
        sink = _sink(False, device)
        _stop(sink, _setup(sink)["stream_id"])
        device.restart()
        sink._on_device_reset()
        assert device.sets == [1, 0]

    def test_stopping_the_sink_switches_it_back_off(self):
        import asyncio

        device = FrameBufferDevice(on=False)
        sink = _sink(False, device)
        _setup(sink)
        sink._running = True
        asyncio.run(sink.stop())
        assert device.sets == [1, 0] and device.closed

    def test_a_device_without_the_control_is_refused_as_before(self):
        device = FakeRenderer(accepts_pixels=False)
        reply = _setup(_sink(False, device))
        assert reply["status"] == "error"
        assert "generates its own patterns" in reply["message"]


class TestControllerGone:
    """A controller that is restarted, or lost, sends no STOP. Its stream
    lapses once its connection is closed and no data has come for a while;
    until 2026-12-15 frame_buffer then stayed on for good."""

    T = 1000.0  # a time.monotonic() reading

    def _streaming(self, monkeypatch):
        from ltp_serial_sink import sink as module

        self.now = self.T
        monkeypatch.setattr(module.time, "monotonic", lambda: self.now)
        self.timeout = module.ORPHAN_STREAM_TIMEOUT_S
        device = FrameBufferDevice(on=False)
        sink = _sink(False, device)
        conn = SimpleNamespace(is_closed=False, peer_ip="127.0.0.1")
        reply = sink._handle_message(Message(MessageType.STREAM_SETUP, 1), conn)
        assert reply.data["status"] == "ok"
        return sink, device, conn

    def _check(self, sink, at):
        self.now = self.T + at
        sink._lapse_orphaned_streams(self.now)

    def _data(self, sink):
        sink._submit_frame = lambda pixels: None
        sink._pixel_buffer = np.zeros((8, 3), dtype=np.uint8)
        pixels = np.zeros((8, 3), dtype=np.uint8)
        sink._controls.get_value = lambda cid, get=sink._controls.get_value: (
            False if cid == "test_mode" else get(cid))
        sink._handle_data_packet(SimpleNamespace(
            pixel_count=8, pixel_data=pixels, chunk_index=0,
            color_format=SimpleNamespace(name="RGB")))

    def test_a_stream_lapses_when_its_controller_is_gone(self, monkeypatch):
        sink, device, conn = self._streaming(monkeypatch)
        conn.is_closed = True
        self._check(sink, 0)
        self._check(sink, self.timeout - 1)
        assert device.on, "not at once"
        self._check(sink, self.timeout)
        assert device.sets == [1, 0] and not sink._stream_manager.active_streams

    def test_a_quiet_stream_with_its_controller_stays(self, monkeypatch):
        sink, device, _ = self._streaming(monkeypatch)
        self._check(sink, 100 * self.timeout)
        assert device.on

    def test_data_keeps_a_stream_whose_controller_reconnected(self, monkeypatch):
        sink, device, conn = self._streaming(monkeypatch)
        conn.is_closed = True
        self._check(sink, 0)
        self.now = self.T + self.timeout - 1
        self._data(sink)
        self._check(sink, self.timeout + 5)
        assert device.on

    def test_data_after_the_lapse_brings_the_stream_back(self, monkeypatch):
        sink, device, conn = self._streaming(monkeypatch)
        conn.is_closed = True
        self._check(sink, 0)
        self._check(sink, self.timeout)
        self._data(sink)
        assert device.on and sink._stream_manager.active_streams
        self._check(sink, 2 * self.timeout)
        assert device.sets == [1, 0, 1, 0], "and it lapses again"

    def test_a_stop_after_all_leaves_nothing_to_bring_back(self, monkeypatch):
        sink, device, conn = self._streaming(monkeypatch)
        stream = sink._stream_manager.active_streams[0]
        conn.is_closed = True
        self._check(sink, 0)
        self._check(sink, self.timeout)
        _stop(sink, stream)
        self._data(sink)
        assert not device.on


class TestRefusalKeepsTheLink:
    """A NAK is an answer: the device is there and the link works."""

    def _renderer(self, error):
        from ltp_serial_sink.v2_renderer import DeviceControl

        class Device(FakeDevice):
            def set_control(self, ctrl_id, value, ctrl_type):
                raise error

        renderer = _renderer(ORDINARY)
        renderer._device = Device()
        renderer._controls = {FRAME_BUFFER_ID: DeviceControl(
            id=FRAME_BUFFER_ID, name="frame_buffer", control_type="bool")}
        return renderer

    def test_a_refused_value_keeps_the_device_open(self):
        from ltp_serial_cli.exceptions import LtpDeviceError

        renderer = self._renderer(LtpDeviceError(0x04, 0x41))
        assert not renderer.set_control(FRAME_BUFFER_ID, 1)
        assert renderer.is_connected() and not renderer._device.closed

    def test_no_answer_still_drops_the_device(self):
        renderer = self._renderer(LtpTimeoutError("no answer"))
        device = renderer._device
        assert not renderer.set_control(FRAME_BUFFER_ID, 1)
        assert device.closed and not renderer.is_connected()

    def test_refused_reads_keep_the_device_open(self):
        # An Uno with 160 LEDs cannot fit them all in one answer and says
        # BUFFER_OVERFLOW. Until 2026-12-15 that closed the link, and opening
        # it again restarts the Uno.
        from ltp_serial_cli.exceptions import LtpDeviceError

        def refuse(*args):
            raise LtpDeviceError(0x05, 0x11)

        renderer = self._renderer(None)
        device = renderer._device
        device.get_pixels = device.get_control = device.set_name = refuse
        assert renderer.get_pixels() is None
        assert renderer.get_control(FRAME_BUFFER_ID) is None
        assert renderer.set_name("x") is None
        assert renderer.is_connected() and not device.closed
