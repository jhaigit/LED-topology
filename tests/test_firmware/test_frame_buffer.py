"""Tests for the frame buffer of ltp_stream_serial (frame_buffer.h).

With the frame_buffer control on, the Teensy 4.0 build keeps frames in RAM:
the pattern engine draws into the buffer, or the host fills it with pixel
commands. The buffer code touches no hardware, so it is compiled here for the
host with the engine and driven through frame_buffer_harness.cpp.

What is checked:

- the engine's fxWireIndex() puts logical pixel i where the wiring table in
  the sketch's README says the LED is, for every matrix_layout;
- a pattern drawn into the buffer is the frame the stream driver would send;
- pixels from the host land on the right LEDs, read back as written, and
  replace a pattern frame rather than mix with it.

Sending the buffer (PJRC's WS2812Serial, ws2812_buffer_teensy4.h) and the
protocol handlers in the sketch need the board and are not covered here.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

from .fx_host import LIB, ROOT, build_harness, run_job

SKETCH = ROOT / "arduino" / "ltp_stream_serial"
HARNESS_SRC = Path(__file__).with_name("frame_buffer_harness.cpp")

BUFFER_PIXELS = 256  # FRAME_BUFFER_PIXELS of the Teensy 4.0 build
PANEL = (256, 16)    # the 16 x 16 panel: pixels, width

SERPENTINE, VERTICAL_FIRST, ORIGIN_BOTTOM = 1, 2, 4
ALL_LAYOUTS = range(8)
RAINBOW, PLASMA = 2, 11

pytestmark = pytest.mark.skipif(shutil.which("g++") is None, reason="g++ not installed")


@pytest.fixture(scope="module")
def harness(tmp_path_factory):
    exe = tmp_path_factory.mktemp("frame_buffer") / "frame_buffer_harness"
    subprocess.run(
        ["g++", "-std=gnu++17", "-O1", "-Wall", "-Wextra", "-Werror",
         "-fsanitize=undefined,address", "-fno-sanitize-recover=undefined",
         "-DFX_EXTENDED=1", f"-DFRAME_BUFFER_PIXELS={BUFFER_PIXELS}",
         f"-I{LIB}", f"-I{SKETCH}", str(HARNESS_SRC), str(LIB / "ltp_fx.cpp"), "-o", str(exe)],
        check=True,
    )
    return exe


@pytest.fixture(scope="module")
def engine(tmp_path_factory):
    return build_harness(tmp_path_factory.mktemp("fx_for_buffer"), extended=True)


def run(harness, *ops, n=PANEL[0], width=PANEL[1], layout=SERPENTINE):
    """(buffer by wire position, pixels by logical index, wire index of each, host owned)."""
    raw = subprocess.run([str(harness), str(n), str(width), str(layout), *ops],
                         check=True, capture_output=True).stdout
    assert len(raw) == BUFFER_PIXELS * 3 + n * 3 + n * 2 + 1
    buffer = [tuple(raw[i * 3: i * 3 + 3]) for i in range(BUFFER_PIXELS)]
    base = BUFFER_PIXELS * 3
    logical = [tuple(raw[base + i * 3: base + i * 3 + 3]) for i in range(n)]
    base += n * 3
    wire = [raw[base + 2 * i] | raw[base + 2 * i + 1] << 8 for i in range(n)]
    return buffer, logical, wire, bool(raw[-1])


def host_pixel(i):
    """What the harness's host sends for logical pixel i."""
    return ((7 * i + 1) & 255, (i >> 3) & 255, (255 - i) & 255)


def panel_position(wire, width, height, layout):
    """(column, row) of the LED `wire` places along the chain, row 0 at the top.

    Written from the wiring table in the sketch's README, not from the engine.
    """
    serpentine = bool(layout & SERPENTINE)
    if layout & VERTICAL_FIRST:
        line, along = divmod(wire, height)          # the chain runs along columns
        if serpentine and line & 1:
            along = height - 1 - along
        row = height - 1 - along if layout & ORIGIN_BOTTOM else along
        return line, row
    line, along = divmod(wire, width)               # the chain runs along rows
    if serpentine and line & 1:
        along = width - 1 - along
    row = height - 1 - line if layout & ORIGIN_BOTTOM else line
    return along, row


def logical_position(index, width, height, layout):
    """(column, row) a host means by pixel `index`: row by row from the top left,
    or column by column if the matrix is wired in columns."""
    if layout & VERTICAL_FIRST:
        return divmod(index, height)
    row, column = divmod(index, width)
    return column, row


@pytest.mark.parametrize("layout", ALL_LAYOUTS)
@pytest.mark.parametrize("n,width", [PANEL, (240, 16), (96, 8), (60, 1)])
def test_wire_index_is_where_the_led_is(harness, layout, n, width):
    height = n // width
    _, _, wire, _ = run(harness, n=n, width=width, layout=layout)
    assert sorted(wire) == list(range(n)), "every LED is some pixel's, once"
    if width == 1:
        assert wire == list(range(n)), "a strip is wired in logical order"
        return
    for index, w in enumerate(wire):
        assert panel_position(w, width, height, layout) == logical_position(index, width, height, layout)


@pytest.mark.parametrize("layout", ALL_LAYOUTS)
def test_pattern_in_the_buffer_is_the_streamed_frame(harness, engine, layout):
    n, width = PANEL
    time = 1234567
    for effect in (RAINBOW, PLASMA):
        buffer, logical, _, host_owned = run(harness, f"pattern:{effect}:{time}", layout=layout)
        raw = run_job(engine, [n, width, layout, effect, 255, 32, 0, 0, 255, 128, 2, 0, time, 0, 1])
        streamed = [tuple(raw[i * 3: i * 3 + 3]) for i in range(n)]
        by_index = [tuple(raw[(n + i) * 3: (n + i) * 3 + 3]) for i in range(n)]
        assert buffer[:n] == streamed, "the buffer holds what fxNext() would have sent"
        assert logical == by_index, "and reads back as fxAt() gives it"
        assert not host_owned


def test_pattern_shorter_than_the_buffer_leaves_the_rest_dark(harness):
    buffer, _, _, _ = run(harness, f"pattern:{RAINBOW}:5000", n=64, width=8)
    assert any(buffer[i] != (0, 0, 0) for i in range(64))
    assert all(p == (0, 0, 0) for p in buffer[64:])


@pytest.mark.parametrize("layout", ALL_LAYOUTS)
def test_host_frame_lands_on_the_right_leds(harness, layout):
    n, width = PANEL
    height = n // width
    buffer, logical, _, host_owned = run(harness, "begin", f"write:0:{n}", layout=layout)
    assert host_owned
    assert logical == [host_pixel(i) for i in range(n)], "read back as written"
    for w in range(n):
        column, row = panel_position(w, width, height, layout)
        index = column * height + row if layout & VERTICAL_FIRST else row * width + column
        assert buffer[w] == host_pixel(index)


def test_host_pixels_replace_the_pattern(harness):
    n = PANEL[0]
    buffer, logical, _, host_owned = run(harness, f"pattern:{RAINBOW}:5000", "begin", "write:40:8")
    assert host_owned
    for i in range(n):
        assert logical[i] == (host_pixel(i) if 40 <= i < 48 else (0, 0, 0))
    assert sum(p != (0, 0, 0) for p in buffer) == 8


def test_second_host_command_keeps_the_first(harness):
    _, logical, _, _ = run(harness, "begin", "fill:0:256:9:8:7", "begin", "write:16:4")
    for i in range(256):
        assert logical[i] == (host_pixel(i) if 16 <= i < 20 else (9, 8, 7))


def test_fill_range_is_logical_pixels(harness):
    # The second row of the serpentine panel is wired right to left.
    buffer, logical, wire, _ = run(harness, "begin", "fill:16:20:1:2:3")
    assert [i for i, p in enumerate(logical) if p == (1, 2, 3)] == [16, 17, 18, 19]
    assert sorted(i for i, p in enumerate(buffer) if p == (1, 2, 3)) == [28, 29, 30, 31]
    assert wire[16:20] == [31, 30, 29, 28]


def test_empty_fill_changes_nothing(harness):
    buffer, _, _, _ = run(harness, "begin", "fill:10:10:255:255:255")
    assert all(p == (0, 0, 0) for p in buffer)
