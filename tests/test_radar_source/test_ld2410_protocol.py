"""LD2410 byte protocol: command frames, report and ack parsing, resync."""

import pytest

from ltp_radar_source import ld2410

# Command frames as the ld2410-ble 0.2.0 library (Home Assistant's) sends
# them over BLE, copied from its const.py: an independent check of our framing.
REF_PASSWORD = b"\xfd\xfc\xfb\xfa\x08\x00\xa8\x00HiLink\x04\x03\x02\x01"
REF_ENABLE_CONFIG = b"\xfd\xfc\xfb\xfa\x04\x00\xff\x00\x01\x00\x04\x03\x02\x01"
REF_ENGINEERING = b"\xfd\xfc\xfb\xfa\x02\x00b\x00\x04\x03\x02\x01"
REF_END_CONFIG = b"\xfd\xfc\xfb\xfa\x02\x00\xfe\x00\x04\x03\x02\x01"

# An engineering report written out by hand from the documented layout (not
# produced by encode_report, so the parser is checked against bytes it did
# not make). State 3 (both); moving 30 cm e60; static 0 cm e57; detection 0;
# max gates 8/8; 9 moving and 9 static gate energies; light 3, OUT pin 5.
HAND_ENGINEERING = bytes.fromhex(
    "F4F3F2F1 2300 01 AA 03 1E00 3C 0000 39 0000 08 08"
    " 3C 22 05 03 03 04 03 06 05"
    " 00 00 39 10 13 06 06 08 04"
    " 03 05 55 00 F8F7F6F5".replace(" ", "")
)
# A basic report: static target at 81 cm, energy 59, detection 81 cm.
HAND_BASIC = bytes.fromhex("F4F3F2F1 0D00 02 AA 02 0000 00 5100 3B 5100 55 00 F8F7F6F5".replace(" ", ""))
# The ack to "enable config": status 0, protocol version 1, buffer 0x40.
HAND_ACK = bytes.fromhex("FDFCFBFA 0800 FF01 0000 0100 4000 04030201".replace(" ", ""))


def test_command_frames_match_reference_library():
    assert ld2410.password_command("HiLink") == REF_PASSWORD
    assert ld2410.enable_config_command() == REF_ENABLE_CONFIG
    assert ld2410.engineering_command(True) == REF_ENGINEERING
    assert ld2410.end_config_command() == REF_END_CONFIG


@pytest.mark.parametrize("bad", ["", "Hi", "HiLink1", "HiLïnk"])
def test_password_must_be_six_ascii_characters(bad):
    with pytest.raises((ValueError, UnicodeEncodeError)):
        ld2410.password_command(bad)


def test_parses_hand_written_engineering_report():
    (r,) = ld2410.FrameParser().feed(HAND_ENGINEERING)
    assert isinstance(r, ld2410.RadarReport)
    assert r.engineering and r.moving and r.static
    assert r.state_name == "moving+static"
    assert (r.moving_distance_cm, r.moving_energy) == (30, 60)
    assert (r.static_distance_cm, r.static_energy) == (0, 57)
    assert (r.max_moving_gate, r.max_static_gate) == (8, 8)
    assert r.moving_gate_energy == [60, 34, 5, 3, 3, 4, 3, 6, 5]
    assert r.static_gate_energy == [0, 0, 57, 16, 19, 6, 6, 8, 4]
    assert r.extra == b"\x03\x05"


def test_parses_hand_written_basic_report():
    (r,) = ld2410.FrameParser().feed(HAND_BASIC)
    assert not r.engineering and not r.moving and r.static
    assert (r.static_distance_cm, r.static_energy, r.detection_distance_cm) == (81, 59, 81)
    assert r.moving_gate_energy == []


def test_parses_ack():
    (a,) = ld2410.FrameParser().feed(HAND_ACK)
    assert isinstance(a, ld2410.CommandAck)
    assert a.command == ld2410.CMD_ENABLE_CONFIG and a.ok
    assert a.data == b"\x01\x00\x40\x00"


def test_encode_round_trips():
    r = ld2410.RadarReport(
        1, 250, 80, 0, 0, 250, True, 8, 8, list(range(9)), list(range(10, 19)), b"\x10\x00"
    )
    (back,) = ld2410.FrameParser().feed(ld2410.encode_report(r))
    assert back == r
    assert ld2410.encode_report(r) == ld2410.encode_report(back)


def test_frames_split_across_notifications():
    """BLE notifications need not align with frames: feed one byte at a time."""
    stream = HAND_ACK + HAND_ENGINEERING + HAND_BASIC
    p = ld2410.FrameParser()
    out = []
    for b in stream:
        out += p.feed(bytes([b]))
    assert [type(f).__name__ for f in out] == ["CommandAck", "RadarReport", "RadarReport"]
    assert p.bad_frames == 0


def test_resyncs_after_junk_and_corruption():
    corrupt_tail = HAND_BASIC[:-1] + b"\x00"
    huge_length = b"\xf4\xf3\xf2\xf1\xff\x7f"
    p = ld2410.FrameParser()
    out = p.feed(b"\x00\x11junk" + corrupt_tail + huge_length + HAND_ENGINEERING)
    assert len(out) == 1 and out[0].engineering
    assert p.bad_frames >= 2
    assert p.skipped_bytes > 0


def test_well_delimited_but_malformed_report_is_counted_not_raised():
    body = bytes([0x07, 0xAA]) + bytes(9) + b"\x55\x00"  # unknown report type 7
    frame = ld2410.REPORT_HEADER + len(body).to_bytes(2, "little") + body + ld2410.REPORT_TAIL
    p = ld2410.FrameParser()
    assert p.feed(frame + HAND_BASIC)[0].static_energy == 59
    assert p.bad_frames == 1
