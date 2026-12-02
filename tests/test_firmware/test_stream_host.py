"""The frame_buffer control of ltp_stream_serial, on the sketch as a whole.

The Teensy 4.0 build can keep frames in RAM instead of calculating every pixel
as it is sent, and switches between the two with its frame_buffer control.
Here the real sketch is compiled for the host (stream_host.py) and driven
through the serial protocol with packets built by the host's own code.

What is checked:

- the board starts streaming, as before, and ignores pixel data;
- frame_buffer hands the LED pin to the buffered driver and back, and a
  pattern looks the same either way;
- with it on, pixel data from the host is taken, shown when the host says,
  put on the right LEDs, read back, and refused with the right error when it
  does not fit;
- the settings that do not fit a frame buffer are refused, and the setting
  survives a restart, including on a board that stored its settings before
  the control existed.

Not covered: the drivers themselves. What stands in for them records which was
asked to send what; whether PJRC's WS2812Serial and the stream driver put it
on the pin is for the board to show.
"""

import shutil
import struct

import pytest

from ltp_serial_cli.protocol import (
    CAPS_FRAME_ACK,
    CAPS_NO_PIXEL_INPUT,
    CMD_ACK,
    CMD_CONTROL_RESPONSE,
    CMD_FRAME_ACK,
    CMD_HELLO,
    CMD_INFO_RESPONSE,
    CMD_LOAD_CONFIG,
    CMD_NAK,
    CMD_PIXEL_FRAME,
    CMD_PIXEL_FRAME_RLE,
    CMD_PIXEL_RESPONSE,
    CMD_PIXEL_SET_ALL,
    CMD_PIXEL_SET_RANGE,
    CMD_RESET_CONFIG,
    CMD_SAVE_CONFIG,
    CMD_SET_CONTROL,
    CMD_SHOW,
    ERR_BUFFER_OVERFLOW,
    ERR_INVALID_LENGTH,
    ERR_INVALID_PARAM,
    ERR_NOT_SUPPORTED,
    ERR_PIXEL_OVERFLOW,
    FLAG_ACK_REQ,
    INFO_ALL,
    INFO_CONTROLS,
    INFO_STATS,
    LtpPacket,
    LtpProtocol,
)

from .stream_host import Board, Buffered, PinTo, Streamed, build

pytestmark = pytest.mark.skipif(shutil.which("g++") is None, reason="g++ not installed")

# Control numbers, as in ltp_fx_controls.h.
BRIGHTNESS, AUTO_SHOW, FRAME_ACK, LOCAL_MODE, NUM_PIXELS, LED_TYPE = 0, 3, 4, 6, 8, 9
COLOR_ORDER, FRAME_BUFFER = 12, 24

# Patterns, as in ltp_fx.h.
RAINBOW, FIRE, PLASMA, FIREWORKS = 2, 3, 11, 13

LED_APA102 = 1

# The Teensy 4.0 build's panel (config.h): 16 x 16, serpentine rows, and a
# frame buffer of that size.
PANEL_WIDTH = 16
PANEL_PIXELS = 256
DEFAULT_BRIGHTNESS = 64

# Where HELLO and INFO_ALL carry the second capability byte.
CAPS_2_AT = 9

RED, GREEN, BLUE, BLACK = (255, 0, 0), (0, 255, 0), (0, 0, 255), (0, 0, 0)

P = LtpProtocol


@pytest.fixture(scope="module")
def exe(tmp_path_factory):
    return build(tmp_path_factory.mktemp("stream_host"))


def set_control(control, value):
    return P.build_set_control_uint8(control, value)


def buffer_on():
    return set_control(FRAME_BUFFER, 1)


def fill(colour):
    return P.build_pixel_set_all(*colour)


def with_ack(cmd, payload=b""):
    """A command the host wants answered either way."""
    return P.build_packet(cmd, payload, FLAG_ACK_REQ)


def frames(step):
    return [r for r in step if isinstance(r, (Streamed, Buffered))]


def replies(step):
    return [r for r in step if isinstance(r, LtpPacket)]


def naks(step):
    """(command, error) of every refusal in a step."""
    return [tuple(r.payload) for r in replies(step) if r.cmd == CMD_NAK]


def acked(step, cmd=CMD_SET_CONTROL):
    """Every reply in the step is an ACK of `cmd`; how many there were."""
    answers = replies(step)
    assert all(r.cmd == CMD_ACK and r.payload[0] == cmd for r in answers), answers
    return len(answers)


def control_value(step, control):
    """The value in the step's reply to GET_CONTROL for `control`."""
    for r in replies(step):
        if r.cmd == CMD_CONTROL_RESPONSE and r.payload[0] == control:
            return int.from_bytes(r.payload[1:], "little")
    raise AssertionError(f"no value for control {control} in {step}")


def wire_index(logical):
    """Place along the chain of a logical pixel of the serpentine panel."""
    row, column = divmod(logical, PANEL_WIDTH)
    return row * PANEL_WIDTH + (PANEL_WIDTH - 1 - column if row & 1 else column)


def host_frame(count=PANEL_PIXELS):
    """Pixel data in which no two pixels are alike."""
    return bytes(v for i in range(count) for v in (i & 255, (i * 7 + 3) & 255, 255 - (i & 255)))


def as_pixels(data):
    return [tuple(data[i:i + 3]) for i in range(0, len(data), 3)]


# --- stream mode is unchanged ----------------------------------------------

def test_starts_by_streaming(exe):
    boot, later = Board(exe).wait(100).run()
    assert [type(r) for r in boot if not isinstance(r, LtpPacket)] == [Streamed]
    assert frames(boot)[0].count == PANEL_PIXELS
    [hello] = replies(boot)
    assert hello.cmd == CMD_HELLO
    assert hello.payload[CAPS_2_AT] & CAPS_NO_PIXEL_INPUT
    assert not hello.payload[CAPS_2_AT] & CAPS_FRAME_ACK
    assert len(frames(later)) >= 5
    assert all(isinstance(r, Streamed) for r in later)


def test_streaming_drops_pixel_data(exe):
    steps = (Board(exe)
             .send(fill(RED), P.build_pixel_frame(0, 0, host_frame()), P.build_show(1))
             .send(with_ack(CMD_PIXEL_SET_ALL, bytes([0xFF, *RED])))
             .wait(50)
             .send(P.build_get_info(INFO_STATS))
             .run())
    assert replies(steps[1]) == []
    assert naks(steps[2]) == [(CMD_PIXEL_SET_ALL, ERR_NOT_SUPPORTED)]
    assert frames(steps[3]) and all(isinstance(r, Streamed) for r in steps[3])
    [stats] = replies(steps[4])
    packets, _, pixel_bytes = struct.unpack_from("<3I", stats.payload)
    assert (packets, pixel_bytes) == (4, 0), "counted, none of it kept"


def test_the_control_is_listed_and_off(exe):
    steps = Board(exe).send(P.build_get_info(INFO_CONTROLS), P.build_get_control(FRAME_BUFFER)).run()
    listing = next(r for r in replies(steps[1]) if r.cmd != CMD_CONTROL_RESPONSE)
    assert b"frame_buffer\0" in listing.payload
    assert control_value(steps[1], FRAME_BUFFER) == 0


# --- switching ----------------------------------------------------------------

def test_switching_on_hands_the_pin_to_the_buffered_driver(exe):
    steps = (Board(exe)
             .send(buffer_on())
             .wait(100)
             .send(P.build_get_info(INFO_ALL), P.build_get_control(FRAME_BUFFER))
             .run())
    assert acked(steps[1]) == 1
    assert [r for r in steps[1] if isinstance(r, PinTo)] == [PinTo(buffer=True)]
    shown = frames(steps[2])
    assert len(shown) >= 5
    assert all(isinstance(r, Buffered) for r in steps[2]), "the stream driver sends nothing more"
    assert all(f.count == PANEL_PIXELS for f in shown)
    assert all(f.brightness == 255 for f in shown), "the pattern has its brightness in it already"
    info = next(r for r in replies(steps[3]) if r.cmd == CMD_INFO_RESPONSE)
    assert info.payload[CAPS_2_AT] & CAPS_FRAME_ACK
    assert not info.payload[CAPS_2_AT] & CAPS_NO_PIXEL_INPUT, "a host that asks now may send pixels"
    assert control_value(steps[3], FRAME_BUFFER) == 1


@pytest.mark.parametrize("effect", [RAINBOW, FIRE, PLASMA, FIREWORKS])
def test_a_pattern_is_the_same_frames_either_way(exe, effect):
    streamed = Board(exe).send(set_control(LOCAL_MODE, effect), P.build_nop()).wait(200).run()
    buffered = Board(exe).send(set_control(LOCAL_MODE, effect), buffer_on()).wait(200).run()
    one = [f.pixels for f in frames(streamed[2])]
    other = [f.pixels for f in frames(buffered[2])]
    assert all(isinstance(f, Streamed) for f in frames(streamed[2]))
    assert all(isinstance(f, Buffered) for f in frames(buffered[2]))
    assert len(one) >= 10
    assert one == other
    assert len(set(map(tuple, one))) > 1, "and it moves"


def test_colour_order_goes_to_either_driver(exe):
    steps = (Board(exe)
             .send(set_control(COLOR_ORDER, 0)).wait(20)
             .send(set_control(COLOR_ORDER, 1)).wait(20)
             .send(buffer_on()).wait(20)
             .send(set_control(COLOR_ORDER, 0)).wait(20)
             .run())
    first, second = frames(steps[2])[-1].order, frames(steps[4])[-1].order
    assert sorted(first) == sorted(second) == [0, 1, 2] and first != second
    assert frames(steps[6])[-1].order == second
    assert frames(steps[8])[-1].order == first


def test_switching_off_returns_to_streaming(exe):
    steps = (Board(exe)
             .send(buffer_on()).wait(40)
             .send(fill(RED), P.build_show(1))
             .send(set_control(FRAME_BUFFER, 0))
             .wait(60)
             .send(with_ack(CMD_PIXEL_SET_ALL, bytes([0xFF, *RED])), P.build_get_info(INFO_ALL))
             .run())
    assert [r for r in steps[4] if isinstance(r, PinTo)] == [PinTo(buffer=False)]
    assert len(frames(steps[5])) >= 3, "the pattern is back; the host's pixels went with the buffer"
    assert all(isinstance(r, Streamed) for r in steps[5])
    assert any(p != RED for p in frames(steps[5])[-1].pixels)
    assert naks(steps[6]) == [(CMD_PIXEL_SET_ALL, ERR_NOT_SUPPORTED)]
    info = next(r for r in replies(steps[6]) if r.cmd == CMD_INFO_RESPONSE)
    assert info.payload[CAPS_2_AT] & CAPS_NO_PIXEL_INPUT


# --- pixels from the host -------------------------------------------------------

def test_host_pixels_wait_for_show(exe):
    steps = (Board(exe)
             .send(buffer_on(), set_control(BRIGHTNESS, 40)).wait(40)
             .send(fill(RED))
             .wait(60)
             .send(P.build_show(1))
             .wait(60)
             .run())
    assert frames(steps[3]) == [] and replies(steps[3]) == []
    assert frames(steps[4]) == [], "the pattern has stopped and the host's frame is not shown yet"
    [frame] = frames(steps[5])
    assert isinstance(frame, Buffered)
    assert frame.pixels == [RED] * PANEL_PIXELS
    assert frame.brightness == 40, "the host's pixels are dimmed by the brightness control"
    assert replies(steps[5]) == [], "no reply to SHOW unless frame_ack is on"
    assert frames(steps[6]) == [], "and it stays until the host shows another"


def test_brightness_change_applies_from_the_next_show(exe):
    steps = (Board(exe)
             .send(buffer_on()).wait(40)
             .send(fill(RED), P.build_show(1))
             .send(set_control(BRIGHTNESS, 20)).wait(40)
             .send(P.build_show(2))
             .run())
    assert [f.brightness for f in frames(steps[3])] == [DEFAULT_BRIGHTNESS]
    assert frames(steps[4]) == [] and frames(steps[5]) == []
    assert [f.brightness for f in frames(steps[6])] == [20]


def test_auto_show_and_frame_ack(exe):
    steps = (Board(exe)
             .send(buffer_on(), set_control(AUTO_SHOW, 1), set_control(FRAME_ACK, 1))
             .send(P.build_pixel_frame(0, 0, host_frame()))
             .send(P.build_show(0x1234))
             .send(set_control(AUTO_SHOW, 0), set_control(FRAME_ACK, 0))
             .send(fill(GREEN))
             .send(P.build_show(0x1235))
             .run())
    assert acked(steps[1]) == 3
    assert len(frames(steps[2])) == 1, "auto_show: shown as soon as it has arrived"
    assert replies(steps[2]) == []
    [ack] = replies(steps[3])
    assert ack.cmd == CMD_FRAME_ACK and ack.payload[:2] == bytes([0x34, 0x12])
    assert acked(steps[4]) == 2
    assert frames(steps[5]) == []
    assert len(frames(steps[6])) == 1 and replies(steps[6]) == []


def test_host_frame_goes_to_the_right_leds_and_reads_back(exe):
    data = host_frame()
    steps = (Board(exe)
             .send(buffer_on()).wait(40)
             .send(P.build_pixel_frame(0, 0, data), P.build_show(1))
             .send(P.build_get_pixels(0, 0, PANEL_PIXELS))
             .run())
    [frame] = frames(steps[3])
    sent = as_pixels(data)
    for logical in range(PANEL_PIXELS):
        assert frame.pixels[wire_index(logical)] == sent[logical]
    assert frame.pixels[PANEL_WIDTH] == sent[2 * PANEL_WIDTH - 1], "the second row is wired backwards"
    [readback] = replies(steps[4])
    assert readback.cmd == CMD_PIXEL_RESPONSE
    assert readback.payload[5:] == data, "read back as the host sent it, undimmed"


def test_first_host_command_clears_the_pattern_and_later_ones_add(exe):
    row = PANEL_WIDTH
    steps = (Board(exe)
             .send(buffer_on()).wait(40)
             .send(P.build_pixel_set_range(0, row, 2 * row, *GREEN), P.build_show(1))
             .send(P.build_pixel_frame(0, 4 * row, bytes(BLUE) * 3), P.build_show(2))
             .run())
    [first] = frames(steps[3])
    assert first.pixels[row:2 * row] == [GREEN] * row
    assert first.pixels[:row] + first.pixels[2 * row:] == [BLACK] * (PANEL_PIXELS - row)
    [second] = frames(steps[4])
    assert second.pixels[row:2 * row] == [GREEN] * row
    assert second.pixels[4 * row:4 * row + 3] == [BLUE] * 3
    assert sum(p != BLACK for p in second.pixels) == row + 3


def test_pixel_data_that_does_not_fit_is_refused(exe):
    def frame_packet(strip, start, count, pixels_sent):
        return P.build_packet(CMD_PIXEL_FRAME, struct.pack("<BHH", strip, start, count) + bytes(3 * pixels_sent))

    board = (Board(exe)
             .send(buffer_on()).wait(40)
             .send(P.build_pixel_set_range(0, 250, PANEL_PIXELS + 1, *RED))    # 3: past the end
             .send(P.build_pixel_set_range(0, PANEL_PIXELS, PANEL_PIXELS, *RED))  # 4: starts past the end
             .send(frame_packet(0, 250, 10, 10))                                # 5: runs past the end
             .send(frame_packet(0, 0, 10, 5))                                   # 6: less data than it says
             .send(frame_packet(1, 0, 4, 4))                                    # 7: no such strip
             .send(P.build_pixel_set_all(*RED, strip_id=1))                     # 8: no such strip
             .send(P.build_packet(CMD_PIXEL_FRAME_RLE, bytes(8)))               # 9: a form not taken
             .send(P.build_packet(CMD_PIXEL_SET_ALL, bytes(2)))                 # 10: too short
             .send(frame_packet(0, 0, 300, 300))                                # 11: more than the buffer holds
             .send(with_ack(0x00))                                              # 12: NOP, to show we are in step
             .wait(60))                                                         # 13
    steps = board.run()
    assert naks(steps[3]) == [(CMD_PIXEL_SET_RANGE, ERR_PIXEL_OVERFLOW)]
    assert naks(steps[4]) == [(CMD_PIXEL_SET_RANGE, ERR_PIXEL_OVERFLOW)]
    assert naks(steps[5]) == [(CMD_PIXEL_FRAME, ERR_PIXEL_OVERFLOW)]
    assert naks(steps[6]) == [(CMD_PIXEL_FRAME, ERR_INVALID_LENGTH)]
    assert naks(steps[7]) == [(CMD_PIXEL_FRAME, ERR_INVALID_PARAM)]
    assert naks(steps[8]) == [(CMD_PIXEL_SET_ALL, ERR_INVALID_PARAM)]
    assert naks(steps[9]) == [(CMD_PIXEL_FRAME_RLE, ERR_NOT_SUPPORTED)]
    assert naks(steps[10]) == [(CMD_PIXEL_SET_ALL, ERR_INVALID_LENGTH)]
    assert naks(steps[11]) == [(CMD_PIXEL_FRAME, ERR_BUFFER_OVERFLOW)]
    assert acked(steps[12], cmd=0x00) == 1
    shown = frames(steps[13])
    assert len(shown) >= 3, "a refused command does not take the LEDs from the pattern"
    assert all(f.brightness == 255 for f in shown)


def test_choosing_a_pattern_takes_the_leds_back(exe):
    steps = (Board(exe)
             .send(buffer_on()).wait(40)
             .send(fill(RED), P.build_show(1)).wait(40)
             .send(set_control(LOCAL_MODE, RAINBOW))
             .wait(60)
             .send(P.build_get_pixels(0, 0, PANEL_PIXELS))
             .run())
    assert frames(steps[4]) == []
    shown = frames(steps[6])
    assert len(shown) >= 3
    assert all(isinstance(f, Buffered) and f.brightness == 255 for f in shown)
    assert any(p != RED for p in shown[-1].pixels)
    [readback] = replies(steps[7])
    assert as_pixels(readback.payload[5:]) != [RED] * PANEL_PIXELS, "read-back is the pattern again"


def test_statistics_count_what_was_taken(exe):
    steps = (Board(exe)
             .send(buffer_on())
             .send(fill(RED), P.build_pixel_frame(0, 0, host_frame()), P.build_show(1))
             .send(P.build_get_info(INFO_STATS))
             .run())
    [stats] = replies(steps[3])
    packets, _, pixel_bytes = struct.unpack_from("<3I", stats.payload)
    assert (packets, pixel_bytes) == (3, 3 * PANEL_PIXELS)


# --- what a frame buffer cannot do ------------------------------------------------

def test_more_leds_than_the_buffer_holds(exe):
    steps = (Board(exe)
             .send(P.build_set_control_uint16(NUM_PIXELS, 300)).wait(30)
             .send(buffer_on(), P.build_get_control(FRAME_BUFFER))             # 3: refused
             .wait(30)                                                         # 4
             .send(P.build_set_control_uint16(NUM_PIXELS, PANEL_PIXELS), buffer_on())  # 5
             .wait(30)                                                         # 6
             .send(P.build_set_control_uint16(NUM_PIXELS, 300), P.build_get_control(NUM_PIXELS))  # 7: refused
             .run())
    assert frames(steps[2])[-1].count == 300, "streaming has no such limit"
    assert naks(steps[3]) == [(CMD_SET_CONTROL, ERR_INVALID_PARAM)]
    assert control_value(steps[3], FRAME_BUFFER) == 0
    assert all(isinstance(r, Streamed) for r in steps[4])

    # LEDs 256 to 299 are still lit and the buffered driver cannot reach them:
    # the stream driver turns them off before it gives up the pin.
    events = [r for r in steps[5] if not isinstance(r, LtpPacket)]
    assert [type(r) for r in events] == [Streamed, PinTo]
    assert (events[0].count, events[0].total) == (0, 300)
    assert events[1] == PinTo(buffer=True)
    assert all(isinstance(r, Buffered) and r.count == PANEL_PIXELS for r in steps[6])

    assert naks(steps[7]) == [(CMD_SET_CONTROL, ERR_INVALID_PARAM)]
    assert control_value(steps[7], NUM_PIXELS) == PANEL_PIXELS


def test_other_led_chips_are_streamed_only(exe):
    steps = (Board(exe)
             .send(buffer_on(), set_control(LED_TYPE, LED_APA102), P.build_get_control(LED_TYPE))
             .send(set_control(FRAME_BUFFER, 0), set_control(LED_TYPE, LED_APA102))
             .send(buffer_on(), P.build_get_control(FRAME_BUFFER))
             .run())
    assert naks(steps[1]) == [(CMD_SET_CONTROL, ERR_INVALID_PARAM)]
    assert control_value(steps[1], LED_TYPE) == 0
    assert acked(steps[2]) == 2
    assert naks(steps[3]) == [(CMD_SET_CONTROL, ERR_INVALID_PARAM)]
    assert control_value(steps[3], FRAME_BUFFER) == 0


def test_fewer_leds_than_the_buffer_holds(exe):
    steps = (Board(exe)
             .send(buffer_on(), P.build_set_control_uint16(NUM_PIXELS, 64)).wait(40)
             .send(fill(BLUE), P.build_show(1))
             .send(P.build_pixel_set_range(0, 0, 65, *RED))
             .run())
    assert acked(steps[1]) == 2
    assert all(f.count == 64 for f in frames(steps[2]))
    [frame] = frames(steps[3])
    assert frame.count == 64 and frame.pixels == [BLUE] * 64
    assert naks(steps[4]) == [(CMD_PIXEL_SET_RANGE, ERR_PIXEL_OVERFLOW)]


# --- the setting is kept ------------------------------------------------------------

def test_saved_setting_starts_the_board_buffered(exe, tmp_path):
    eeprom = tmp_path / "eeprom.bin"
    Board(exe, eeprom).send(buffer_on()).send(P.build_packet(CMD_SAVE_CONFIG)).run()

    steps = Board(exe, eeprom).wait(50).send(fill(RED), P.build_show(1)).run()
    boot = steps[0]
    assert [type(r) for r in boot if not isinstance(r, LtpPacket)] == [PinTo, Buffered]
    [hello] = replies(boot)
    assert not hello.payload[CAPS_2_AT] & CAPS_NO_PIXEL_INPUT, "a host connecting now sends pixels"
    assert all(isinstance(r, Buffered) for r in steps[1])
    assert frames(steps[2])[0].pixels == [RED] * PANEL_PIXELS


def test_load_and_reset_follow_the_stored_setting(exe, tmp_path):
    eeprom = tmp_path / "eeprom.bin"
    Board(exe, eeprom).send(P.build_packet(CMD_SAVE_CONFIG)).run()  # stored: streaming

    steps = (Board(exe, eeprom)
             .send(buffer_on()).wait(30)
             .send(fill(RED), P.build_show(1))
             .send(P.build_packet(CMD_LOAD_CONFIG))        # 4: back to what was stored
             .wait(40)                                     # 5
             .send(buffer_on()).wait(30)                   # 6, 7
             .send(P.build_packet(CMD_RESET_CONFIG))       # 8: factory settings
             .wait(40)                                     # 9
             .send(P.build_get_control(FRAME_BUFFER))      # 10
             .run())
    assert acked(steps[4], cmd=CMD_LOAD_CONFIG) == 1
    assert [r for r in steps[4] + steps[5] if isinstance(r, PinTo)] == [PinTo(buffer=False)]
    assert frames(steps[5]) and all(isinstance(f, Streamed) for f in frames(steps[5]))
    assert all(isinstance(f, Buffered) for f in frames(steps[7]))
    assert [r for r in steps[8] + steps[9] if isinstance(r, PinTo)] == [PinTo(buffer=False)]
    assert frames(steps[9]) and all(isinstance(f, Streamed) for f in frames(steps[9]))
    assert control_value(steps[10], FRAME_BUFFER) == 0


def test_settings_stored_before_the_control_existed_are_kept(exe, tmp_path):
    eeprom = tmp_path / "eeprom.bin"
    board = Board(exe, eeprom).send(set_control(BRIGHTNESS, 99), set_control(LOCAL_MODE, PLASMA))
    board.send(P.build_packet(CMD_SAVE_CONFIG)).run()

    # Make it what the firmware before this one wrote: version 1, and where
    # frame_buffer now is, a byte that meant nothing.
    layout = board.layout
    image = bytearray(eeprom.read_bytes())
    version_at = layout.address + layout.version_offset
    assert image[version_at] == 2
    image[version_at] = 1
    image[layout.address + layout.frame_buffer_offset] = 0xA5
    eeprom.write_bytes(image)

    steps = (Board(exe, eeprom)
             .send(P.build_get_control(BRIGHTNESS), P.build_get_control(LOCAL_MODE),
                   P.build_get_control(FRAME_BUFFER))
             .run())
    assert control_value(steps[1], BRIGHTNESS) == 99, "not thrown away for the defaults"
    assert control_value(steps[1], LOCAL_MODE) == PLASMA
    assert control_value(steps[1], FRAME_BUFFER) == 0
    assert isinstance(frames(steps[0])[0], Streamed)


def test_settings_of_an_unknown_version_give_the_defaults(exe, tmp_path):
    eeprom = tmp_path / "eeprom.bin"
    board = Board(exe, eeprom).send(set_control(BRIGHTNESS, 99), buffer_on())
    board.send(P.build_packet(CMD_SAVE_CONFIG)).run()
    image = bytearray(eeprom.read_bytes())
    image[board.layout.address + board.layout.version_offset] = 3
    eeprom.write_bytes(image)

    steps = Board(exe, eeprom).send(P.build_get_control(BRIGHTNESS), P.build_get_control(FRAME_BUFFER)).run()
    assert control_value(steps[1], BRIGHTNESS) == DEFAULT_BRIGHTNESS
    assert control_value(steps[1], FRAME_BUFFER) == 0
