"""The status display of ltp_stream_serial's Teensy 4.0 build (status_lcd.h).

The real sketch is compiled for the host (stream_host.py) and run under a
clock the test sets. In place of the display's UART stands a transmit buffer
the size of the Teensy core's, emptied at the display's baud rate; what the
sketch puts in it is read here by a model of the display, a SparkFun SerLCD
v2.5, written from its data sheet.

What is checked:

- what the two lines say: the pattern, the LEDs, the counts, and how each is
  cut down to sixteen characters;
- that only cursor moves and printable text are ever sent, nothing during
  the display's start, only what changed afterwards, and the whole screen
  again at intervals, so that a display switched on late catches up;
- that the sketch never writes to a UART without room, where the board would
  stop and wait: the stand-in ends the run if it does, in every test here;
- that the LEDs and the host get the same, byte for byte, from a build with
  the display and one without, and with a display UART that takes nothing.

Not covered, and not coverable here: the wire. That the Teensy's Serial1
sends what it is given, that the SerLCD reads it through the 74AHCT125, and
that the WS2812 line keeps its timing while the display's UART interrupts
(the argument for that is in status_lcd.h) are for the board to show.
"""

import re
import shutil

import pytest

from ltp_serial_cli.protocol import CMD_HELLO, CMD_INFO_RESPONSE, INFO_BUILD, LtpPacket, LtpProtocol

from .stream_host import SKETCH, Board, Streamed, build

pytestmark = pytest.mark.skipif(shutil.which("g++") is None, reason="g++ not installed")

P = LtpProtocol

# Control numbers, as in ltp_fx_controls.h.
LOCAL_MODE, CYCLE_TIME, NUM_PIXELS, LED_TYPE, MATRIX_WIDTH, MATRIX_LAYOUT = 6, 7, 8, 9, 10, 11
FRAME_BUFFER = 24

# Patterns and LED chips, as in ltp_fx.h and ltp_fx_controls.h.
RAINBOW, FIRE, FIREWORKS, CYCLE = 2, 3, 13, 255
LED_APA102, LED_LPD8806 = 1, 2
SERPENTINE, VERTICAL_FIRST, ORIGIN_BOTTOM = 1, 2, 4

# The display, from the SerLCD v2.5 data sheet.
COLUMNS, ROWS = 16, 2
SERLCD_COMMAND = 0xFE
SERLCD_SETTING = 0x7C
SET_CURSOR = 0x80
ROW_2_POSITION = 64

# The size of the core's Serial1 transmit buffer, less the byte it never uses.
UART_BUFFER = 63

# Time for a whole screen to leave the UART at 9600 baud, and some over.
SETTLE_MS = 60


def setting(name):
    """A number from the sketch's config.h, so the tests follow it."""
    found = re.search(rf"^#define {name}\s+(\d+)", (SKETCH / "config.h").read_text(), re.MULTILINE)
    assert found, name
    return int(found.group(1))


STARTUP_MS = setting("STATUS_LCD_STARTUP_MS")
INTERVAL_MS = setting("STATUS_LCD_INTERVAL_MS")
PAGE_MS = setting("STATUS_LCD_PAGE_MS")
REPAINT_MS = setting("STATUS_LCD_REPAINT_MS")
FIRMWARE_VERSION = (setting("FIRMWARE_VERSION_MAJOR") << 4) | setting("FIRMWARE_VERSION_MINOR")

FIRST_SCREEN = ["Rainbow         ", "16x16 S   WS2812"]


class Display:
    """A SerLCD v2.5 with a 16 x 2 LCD: what it shows after the bytes it got.

    It takes only what the firmware is meant to send and fails on anything
    else. A place nothing has been written to since switch-on reads as None.
    """

    def __init__(self):
        self.cells = [[None] * COLUMNS for _ in range(ROWS)]
        self.row = self.column = 0
        self.command_next = False

    def feed(self, data):
        for byte in data:
            if self.command_next:
                self.command_next = False
                assert byte & SET_CURSOR, f"an LCD command that does not move the cursor: {byte:#04x}"
                position = byte & ~SET_CURSOR
                if position >= ROW_2_POSITION:
                    self.row, self.column = 1, position - ROW_2_POSITION
                else:
                    self.row, self.column = 0, position
                assert 0 <= self.column < COLUMNS, f"cursor sent off the screen: {position}"
            elif byte == SERLCD_COMMAND:
                self.command_next = True
            else:
                assert byte != SERLCD_SETTING, "a change-of-setting byte went to the display"
                assert 0x20 <= byte <= 0x7E, f"not a printable character: {byte:#04x}"
                assert self.column < COLUMNS, "text ran past the end of a line"
                self.cells[self.row][self.column] = chr(byte)
                self.column += 1
        assert not self.command_next, "a command was left half sent"
        return self

    @property
    def lines(self):
        """The two lines. A place never written reads as NUL, which is never sent."""
        return ["".join(c if c is not None else "\0" for c in row) for row in self.cells]

    @property
    def complete(self):
        return all(c is not None for row in self.cells for c in row)


def screen(lcd):
    """What a display switched on with the controller shows after these steps."""
    return Display().feed(b"".join(lcd)).lines


def set_control(control, value):
    return P.build_set_control_uint8(control, value)


def leds_and_host(steps):
    """Everything the LEDs and the host got, in order, in a form that compares."""
    return [
        (r.cmd, bytes(r.payload)) if isinstance(r, LtpPacket) else r
        for step in steps for r in step
    ]


@pytest.fixture(scope="module")
def exe(tmp_path_factory):
    return build(tmp_path_factory.mktemp("status_lcd"))


@pytest.fixture(scope="module")
def exe_without(tmp_path_factory):
    return build(tmp_path_factory.mktemp("status_lcd_off"), status_lcd=False)


# --- what is sent, and when ----------------------------------------------------


def test_nothing_is_sent_while_the_display_starts(exe):
    board = Board(exe).wait(STARTUP_MS - 1).wait(1)
    board.run()
    power_up, starting, started = board.lcd
    assert power_up == b"" and starting == b""
    # Then the whole screen at once: each line a cursor move and its text.
    assert started == (
        bytes([SERLCD_COMMAND, SET_CURSOR]) + FIRST_SCREEN[0].encode()
        + bytes([SERLCD_COMMAND, SET_CURSOR | ROW_2_POSITION]) + FIRST_SCREEN[1].encode()
    )


def test_the_first_screen_is_the_pattern_and_the_leds(exe):
    board = Board(exe).wait(STARTUP_MS)
    board.run()
    assert screen(board.lcd) == FIRST_SCREEN


def test_nothing_is_sent_while_nothing_changes(exe):
    board = Board(exe).wait(STARTUP_MS).wait(PAGE_MS - 100)
    board.run()
    assert board.lcd[2] == b""


def test_line_2_changes_between_the_leds_and_the_counts(exe):
    board = Board(exe).wait(STARTUP_MS + PAGE_MS + SETTLE_MS).wait(PAGE_MS).wait(PAGE_MS)
    board.run()
    line_1, counts = screen(board.lcd[:2])
    assert line_1 == FIRST_SCREEN[0]
    assert re.fullmatch(r"6\d fps +load 0%", counts), counts  # 60 a second asked for; 62 at 16 ms a frame
    assert screen(board.lcd[:3]) == FIRST_SCREEN
    assert re.fullmatch(r"6\d fps +load 0%", screen(board.lcd[:4])[1])


def test_a_change_of_count_sends_only_the_digits_that_changed(exe):
    # On the counts page the frame rate is the one thing that moves.
    board = Board(exe).wait(STARTUP_MS + PAGE_MS + SETTLE_MS).wait(PAGE_MS - 2 * SETTLE_MS)
    board.run()
    on_counts_page = board.lcd[2]
    assert len(on_counts_page) <= 3 * 4  # at most a cursor move and a digit, a few times over


def test_the_whole_screen_is_sent_again_for_a_display_switched_on_late(exe):
    board = (Board(exe).wait(STARTUP_MS + SETTLE_MS)              # 1: the first screen goes out
             .wait(REPAINT_MS - 2 * SETTLE_MS - 100)              # 2: page changes only
             .wait(200 + 2 * SETTLE_MS))                          # 3: the repaint
    board.run()
    late = Display().feed(board.lcd[2])   # switched on after the first screen
    assert not late.complete              # it has had line 2 only
    assert late.lines[0] == "\0" * COLUMNS
    late.feed(board.lcd[3])
    assert late.complete
    assert late.lines == screen(board.lcd)
    # Both lines whole, whatever the display was showing.
    assert len(board.lcd[3]) >= ROWS * (2 + COLUMNS)


# --- what it says ----------------------------------------------------------------


def test_a_new_pattern_shows_within_the_interval(exe):
    board = (Board(exe).wait(STARTUP_MS + SETTLE_MS)
             .send(set_control(LOCAL_MODE, FIRE)).wait(INTERVAL_MS + SETTLE_MS))
    board.run()
    assert screen(board.lcd)[0] == "Fire            "
    # "Rainbow" to "Fire" and its blanks: one cursor move and the seven places.
    assert len(board.lcd[3]) == 2 + len("Rainbow")


def test_cycle_mode_names_the_pattern_it_has_reached(exe):
    # Two seconds a pattern: the display starts during the first of them.
    assert STARTUP_MS + SETTLE_MS < 2000
    board = (Board(exe)
             .send(P.build_set_control_uint16(CYCLE_TIME, 2), set_control(LOCAL_MODE, CYCLE))
             .wait(STARTUP_MS + SETTLE_MS)      # 2: the first pattern of the cycle
             .wait(2000))                       # 3: two seconds later, the next
    board.run()
    assert screen(board.lcd[:3])[0] == "Scanner    cycle"
    assert screen(board.lcd[:4])[0] == "Rainbow    cycle"


def test_host_pixels_are_named_and_a_pattern_takes_the_line_back(exe):
    shows = INTERVAL_MS + SETTLE_MS  # long enough for a change to reach the display
    board = (Board(exe).wait(STARTUP_MS + SETTLE_MS)
             .send(set_control(FRAME_BUFFER, 1), P.build_pixel_set_all(255, 0, 0)).wait(shows)  # 2, 3
             .wait(PAGE_MS)                                                                     # 4
             .send(set_control(LOCAL_MODE, FIREWORKS)).wait(shows))                             # 5, 6
    board.run()
    assert screen(board.lcd[:4])[0] == "Host pixels     "
    assert re.fullmatch(r"\d+ fps +buffer", screen(board.lcd[:5])[1])  # no load to measure from a buffer
    assert screen(board.lcd)[0] == "Fireworks       "


@pytest.mark.parametrize("controls, line_2", [
    ([], "16x16 S   WS2812"),
    ([(MATRIX_LAYOUT, 0)], "16x16     WS2812"),
    ([(MATRIX_LAYOUT, SERPENTINE | VERTICAL_FIRST | ORIGIN_BOTTOM)], "16x16 SVB WS2812"),
    ([(MATRIX_WIDTH, 8), (MATRIX_LAYOUT, VERTICAL_FIRST | ORIGIN_BOTTOM)], "8x32 VB   WS2812"),
    ([(LED_TYPE, LED_APA102)], "16x16 S   APA102"),
    ([(LED_TYPE, LED_LPD8806)], "16x16 S  LPD8806"),
    # The chip's name in full would leave no space after the size: its first letters.
    ([(MATRIX_LAYOUT, SERPENTINE | VERTICAL_FIRST | ORIGIN_BOTTOM), (LED_TYPE, LED_LPD8806)],
     "16x16 SVB    LPD"),
    ([(MATRIX_WIDTH, 1)], "256 px    WS2812"),
    ([(MATRIX_WIDTH, 1), (NUM_PIXELS, 4000), (LED_TYPE, LED_LPD8806)], "4000 px  LPD8806"),
])
def test_the_leds_line(exe, controls, line_2):
    packets = [
        P.build_set_control_uint16(control, value) if control == NUM_PIXELS
        else set_control(control, value)
        for control, value in controls
    ]
    board = Board(exe).send(*packets).wait(STARTUP_MS + SETTLE_MS)
    board.run()
    assert screen(board.lcd)[1] == line_2


@pytest.mark.parametrize("load, cut, counts", [
    (21, 0, r"6\d fps  load 21%"),
    (100, 0, r"6\d fps load 100%"),
    (21, 3, r"6\d fps 21% cut 3"),
    # No room for the space in "62 fps" any more, then none for the load.
    (21, 12, r"6\dfps 21% cut 12"),
    (100, 150, r"6\d fps   cut 150"),
])
def test_the_counts_line(exe, load, cut, counts):
    # The frames to be cut are the first ones, at 62 a second: all of them
    # have gone by the time the counts page comes up.
    board = Board(exe).load(load).cut_frames(cut).wait(STARTUP_MS + PAGE_MS + SETTLE_MS)
    board.run()
    shown = screen(board.lcd)[1]
    assert len(shown) == COLUMNS
    assert re.fullmatch(counts, shown), shown


def test_cut_frames_stay_on_show(exe):
    # A frame cut short is a fault since power-up: the count does not go away.
    board = Board(exe).cut_frames(2).wait(STARTUP_MS + PAGE_MS + SETTLE_MS).wait(2 * PAGE_MS)
    board.run()
    assert screen(board.lcd)[1].endswith("cut 2")


# --- what it costs the LEDs --------------------------------------------------------

# A run with a bit of everything: patterns, the frame buffer, pixels from the
# host, a new size, and long enough for pages and a repaint.
def busy(board):
    return (board.wait(1500)
            .send(set_control(LOCAL_MODE, FIRE)).wait(2000)
            .send(set_control(LOCAL_MODE, CYCLE)).wait(3000)
            .send(set_control(FRAME_BUFFER, 1)).wait(500)
            .send(P.build_pixel_set_all(0, 255, 0), P.build_show()).wait(1500)
            .send(set_control(LOCAL_MODE, RAINBOW)).wait(1000)
            .send(set_control(FRAME_BUFFER, 0), set_control(MATRIX_WIDTH, 8)).wait(REPAINT_MS)
            .send(P.build_get_info(), P.build_packet(CMD_HELLO)))


def test_the_leds_and_the_host_cannot_tell_it_is_there(exe, exe_without):
    with_display, without = busy(Board(exe)), busy(Board(exe_without))
    assert leds_and_host(with_display.run()) == leds_and_host(without.run())
    assert any(with_display.lcd)       # it was at work the whole time
    assert not any(without.lcd)        # and the other build has none


def test_a_uart_that_takes_nothing_holds_nothing_up(exe):
    # The display's UART stops sending for good. The stand-in ends the run if
    # the sketch writes where there is no room, so getting to the end is the
    # first thing shown: it never waited.
    stuck = busy(Board(exe).display_takes(0))
    steps = stuck.run()
    assert sum(len(sent) for sent in stuck.lcd) <= UART_BUFFER
    # And the LEDs and the host got what they get with a display that works.
    assert leds_and_host(steps) == leds_and_host(busy(Board(exe)).run())


def test_it_catches_up_when_the_uart_takes_bytes_again(exe):
    board = (Board(exe).display_takes(0).wait(STARTUP_MS + 3000)
             .send(set_control(LOCAL_MODE, FIRE)).wait(1000)
             .display_takes(1).wait(REPAINT_MS + SETTLE_MS))
    board.run()
    shown = Display().feed(b"".join(board.lcd))  # never a half-sent line, even then
    assert shown.complete
    assert shown.lines[0] == "Fire            "


def test_frames_keep_their_pace_with_the_display(exe, exe_without):
    def frame_count(board):
        return sum(isinstance(r, Streamed) for step in board.wait(REPAINT_MS + PAGE_MS).run() for r in step)

    assert frame_count(Board(exe)) == frame_count(Board(exe_without))


def test_both_builds_are_the_same_firmware_version(exe, exe_without):
    for build_of in (exe, exe_without):
        [hello] = [r for r in Board(build_of).run()[0] if isinstance(r, LtpPacket) and r.cmd == CMD_HELLO]
        assert hello.payload[2] == FIRMWARE_VERSION


def build_name(build_of):
    """The firmware name the build info gives (INFO_BUILD): the first of its strings."""
    steps = Board(build_of).send(P.build_get_info(INFO_BUILD)).run()
    [info] = [r for r in steps[1] if isinstance(r, LtpPacket) and r.cmd == CMD_INFO_RESPONSE]
    return bytes(info.payload).split(b"\0")[0].decode()


def test_the_build_info_says_whether_the_display_is_built_in(exe, exe_without):
    # The owner, 2026-12-11, debugging a display that stayed blank after its
    # splash screen: "add +LCD to the build info", so `info` tells which build
    # a board runs.
    assert build_name(exe) == "ltp-stream+LCD"
    assert build_name(exe_without) == "ltp-stream"
