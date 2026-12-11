"""Run the ltp_stream_serial sketch on the host, as its Teensy 4.0 build.

stream_host_harness.cpp compiles the real sketch - protocol handlers, control
table, pattern engine, frame buffer, packet parser - with a stand-in for the
board that records what would have been sent to the LEDs. A test gives it a
script (packets from the host, time passing) and gets back, step by step,
what the firmware did.
"""

import struct
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ltp_serial_cli.protocol import LtpProtocol

from .fx_host import LIB, ROOT

SKETCH = ROOT / "arduino" / "ltp_stream_serial"
PROTOCOL_LIB = ROOT / "arduino" / "libraries" / "LtpProtocol" / "src"
HERE = Path(__file__).parent
HARNESS_SRC = HERE / "stream_host_harness.cpp"
STUBS = HERE / "stream_host"


def build(directory, status_lcd=True):
    """Compile the sketch for the host. Sanitizers abort on a bad access or overflow.

    status_lcd=False builds it as config.h does with HAS_STATUS_LCD 0: no
    status display.
    """
    exe = Path(directory) / ("stream_host_harness" if status_lcd else "stream_host_harness_no_lcd")
    subprocess.run(
        ["g++", "-std=gnu++17", "-O1", "-Wall", "-Wextra", "-Werror", "-Wno-unused-function",
         "-fsanitize=undefined,address", "-fno-sanitize-recover=undefined",
         "-D__IMXRT1062__",          # config.h: the Teensy 4.x section
         "-DSTREAM_HOST_PLATFORM",   # the sketch: platform_host.h, not a board
         *([] if status_lcd else ["-DHAS_STATUS_LCD=0"]),
         f"-I{STUBS}", f"-I{SKETCH}", f"-I{LIB}", f"-I{PROTOCOL_LIB}",
         str(HARNESS_SRC), str(LIB / "ltp_fx.cpp"), str(PROTOCOL_LIB / "ltp_protocol.cpp"),
         "-o", str(exe)],
        check=True,
    )
    return exe


@dataclass
class Streamed:
    """A frame sent pixel by pixel by the stream driver."""
    led_type: int
    count: int      # pixels of the pattern
    total: int      # LEDs sent to: more than count when the rest is blanked
    order: tuple    # which of R, G, B goes out first, second, third
    pixels: list    # (r, g, b) by wire position


@dataclass
class Buffered:
    """A frame sent from the frame buffer."""
    count: int
    brightness: int
    order: tuple
    pixels: list


@dataclass
class PinTo:
    """The WS2812 pin changed hands."""
    buffer: bool


@dataclass
class Reboot:
    pass


@dataclass
class Layout:
    """Where the stored settings are in the EEPROM."""
    address: int
    size: int
    version_offset: int
    frame_buffer_offset: int


def _triplets(raw):
    return [tuple(raw[i:i + 3]) for i in range(0, len(raw), 3)]


def _parse(raw):
    """(layout, steps, lcd): each step a list of records, replies as LtpPacket.

    What went to the status display is kept apart, so that a step lists what
    the LEDs and the host got and nothing else: lcd[i] is the bytes sent to
    the display during steps[i].
    """
    assert raw[0:1] == b"I"
    layout = Layout(*struct.unpack_from("<4H", raw, 1))
    at = 9
    steps, step = [], []
    lcd, lcd_step = [], bytearray()
    parser = LtpProtocol()
    while at < len(raw):
        kind = raw[at:at + 1]
        at += 1
        if kind == b".":
            steps.append(step)
            step = []
            lcd.append(bytes(lcd_step))
            lcd_step = bytearray()
        elif kind == b"L":
            (length,) = struct.unpack_from("<H", raw, at)
            at += 2
            lcd_step += raw[at:at + length]
            at += length
        elif kind == b"S":
            led_type, count, total = struct.unpack_from("<BHH", raw, at)
            order = tuple(raw[at + 5:at + 8])
            at += 8
            step.append(Streamed(led_type, count, total, order, _triplets(raw[at:at + 3 * count])))
            at += 3 * count
        elif kind == b"B":
            count, brightness = struct.unpack_from("<HB", raw, at)
            order = tuple(raw[at + 3:at + 6])
            at += 6
            step.append(Buffered(count, brightness, order, _triplets(raw[at:at + 3 * count])))
            at += 3 * count
        elif kind == b"U":
            step.append(PinTo(bool(raw[at])))
            at += 1
        elif kind == b"X":
            step.append(Reboot())
        elif kind == b"H":
            (length,) = struct.unpack_from("<H", raw, at)
            at += 2
            step.extend(parser.feed(raw[at:at + length]))
            at += length
        else:
            raise AssertionError(f"unknown record {kind!r} at {at - 1}")
    if step or lcd_step:    # a restart ends the run inside a step
        steps.append(step)
        lcd.append(bytes(lcd_step))
    return layout, steps, lcd


class Board:
    """One power-up of the firmware. Queue what happens to it, then run()."""

    def __init__(self, exe, eeprom=None):
        self.exe = exe
        self.eeprom = eeprom
        self.script = bytearray()
        self.layout = None
        self.lcd = None     # after run(): the bytes sent to the status display, by step

    def send(self, *packets):
        """Packets from the host, all there when the firmware next looks. One step."""
        data = b"".join(packets)
        self.script += b"P" + struct.pack("<H", len(data)) + data
        return self

    def wait(self, ms):
        """Let time pass. One step."""
        self.script += b"R" + struct.pack("<H", ms)
        return self

    def display_takes(self, bytes_per_ms):
        """The status display's UART sends this many bytes a millisecond from
        now on: 1 at first (9600 baud), 0 for one that takes no more once its
        buffer is full. One step."""
        self.script += b"D" + struct.pack("<H", bytes_per_ms)
        return self

    def cut_frames(self, count):
        """That many of the next stream frames do not go out whole. One step."""
        self.script += b"C" + struct.pack("<H", count)
        return self

    def load(self, percent):
        """The load stream frames report from now on. One step."""
        self.script += b"O" + struct.pack("<H", percent)
        return self

    def run(self):
        """Steps of records: [0] is power-up, then one per call above.

        A run in which the sketch wrote to a display UART with no room - where
        the board would have stopped to wait - fails here.
        """
        command = [str(self.exe)] + ([str(self.eeprom)] if self.eeprom else [])
        raw = subprocess.run(command, input=bytes(self.script), check=True, capture_output=True).stdout
        self.layout, steps, self.lcd = _parse(raw)
        return steps
