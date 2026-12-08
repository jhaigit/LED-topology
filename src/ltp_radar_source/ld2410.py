"""HLK-LD2410 (B/C) serial protocol: report frames, command frames, acks.

The LD2410C speaks the same byte protocol over Bluetooth LE as over its
UART: the BLE link is a transparent pipe (notify on FFF1, write to FFF2).
This module is pure bytes in, objects out, so it is tested without a radar.

Frame layouts (HLK-LD2410 serial protocol; checked against the ld2410-ble
0.2.0 library that Home Assistant uses):

Report (radar -> host)::

    F4 F3 F2 F1 | len (u16 LE) | type | AA | target data ... | 55 | 00 | F8 F7 F6 F5

    type 0x02 basic:       state, moving dist (u16 cm), moving energy,
                           static dist (u16 cm), static energy,
                           detection dist (u16 cm)                 -> len 13
    type 0x01 engineering: the basic fields, then max moving gate N,
                           max static gate N, N+1 moving gate
                           energies, N+1 static gate energies,
                           then extra bytes (light value, OUT pin)  -> len 35 at N=8

Command (host -> radar) and its ack (radar -> host)::

    FD FC FB FA | len (u16 LE) | command word (u16 LE) | value ... | 04 03 02 01
    ack: command word | 0x0100, then status (u16 LE, 0 = success), then data
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

# --- Framing ---------------------------------------------------------------

REPORT_HEADER = b"\xf4\xf3\xf2\xf1"
REPORT_TAIL = b"\xf8\xf7\xf6\xf5"
COMMAND_HEADER = b"\xfd\xfc\xfb\xfa"
COMMAND_TAIL = b"\x04\x03\x02\x01"

REPORT_TYPE_ENGINEERING = 0x01
REPORT_TYPE_BASIC = 0x02
REPORT_HEAD = 0xAA
REPORT_END = 0x55
REPORT_CHECK = 0x00

# Largest in-frame length accepted. The longest real frame is an engineering
# report (35 bytes) or an ack carrying firmware/parameter data (under 40);
# 64 leaves room while keeping a corrupted length field from making the
# parser wait for kilobytes that never come.
MAX_FRAME_LENGTH = 64

# Bytes of a basic report payload (type .. check), see the module docstring.
BASIC_PAYLOAD_LENGTH = 13

# Ack command words have this bit set over the command they answer.
ACK_BIT = 0x0100

# --- Commands --------------------------------------------------------------

CMD_ENABLE_CONFIG = 0x00FF  # value 0x0001; must precede any other command
CMD_END_CONFIG = 0x00FE
CMD_READ_PARAMS = 0x0061  # gate thresholds, farthest gates, no-one duration
CMD_ENGINEERING_ON = 0x0062
CMD_ENGINEERING_OFF = 0x0063
CMD_READ_FIRMWARE = 0x00A0
CMD_BT_PASSWORD = 0x00A8  # BLE only: unlocks the link; 6 ASCII bytes

# The factory Bluetooth password of the LD2410B/C.
DEFAULT_PASSWORD = "HiLink"
PASSWORD_LENGTH = 6

# --- Target state (report byte after the AA head) ---------------------------

STATE_NONE = 0x00
STATE_MOVING = 0x01
STATE_STATIC = 0x02
STATE_BOTH = 0x03

STATE_NAMES = {
    STATE_NONE: "none",
    STATE_MOVING: "moving",
    STATE_STATIC: "static",
    STATE_BOTH: "moving+static",
}


def build_command(command: int, value: bytes = b"") -> bytes:
    """Frame one command for the radar."""
    body = struct.pack("<H", command) + value
    return COMMAND_HEADER + struct.pack("<H", len(body)) + body + COMMAND_TAIL


def password_command(password: str = DEFAULT_PASSWORD) -> bytes:
    """The BLE unlock command. The password is exactly six ASCII characters."""
    raw = password.encode("ascii")
    if len(raw) != PASSWORD_LENGTH:
        raise ValueError(f"LD2410 Bluetooth password must be {PASSWORD_LENGTH} characters")
    return build_command(CMD_BT_PASSWORD, raw)


def enable_config_command() -> bytes:
    return build_command(CMD_ENABLE_CONFIG, struct.pack("<H", 0x0001))


def end_config_command() -> bytes:
    return build_command(CMD_END_CONFIG)


def engineering_command(on: bool = True) -> bytes:
    return build_command(CMD_ENGINEERING_ON if on else CMD_ENGINEERING_OFF)


def read_params_command() -> bytes:
    return build_command(CMD_READ_PARAMS)


# --- Parsed frames ---------------------------------------------------------


@dataclass
class RadarReport:
    """One target report. Distances in cm, energies 0..100."""

    target_state: int
    moving_distance_cm: int
    moving_energy: int
    static_distance_cm: int
    static_energy: int
    detection_distance_cm: int
    engineering: bool = False
    max_moving_gate: int | None = None
    max_static_gate: int | None = None
    moving_gate_energy: list[int] = field(default_factory=list)
    static_gate_energy: list[int] = field(default_factory=list)
    extra: bytes = b""  # engineering tail: light value, OUT pin state

    @property
    def moving(self) -> bool:
        return bool(self.target_state & STATE_MOVING)

    @property
    def static(self) -> bool:
        return bool(self.target_state & STATE_STATIC)

    @property
    def state_name(self) -> str:
        return STATE_NAMES.get(self.target_state, f"0x{self.target_state:02X}")


@dataclass
class CommandAck:
    """The radar's answer to a command."""

    command: int  # the command answered (ack bit removed)
    status: int  # 0 = success
    data: bytes = b""

    @property
    def ok(self) -> bool:
        return self.status == 0


@dataclass
class RadarParams:
    """The radar's detection settings, from the read-parameters ack.

    A gate detects a target when its energy reaches that gate's threshold
    (HLK's tools call these "sensitivity"; a lower number is more
    sensitive). Gates beyond max_moving_gate / max_static_gate are not used
    for detection at all.
    """

    max_gate: int  # N: the radar has gates 0..N
    max_moving_gate: int
    max_static_gate: int
    moving_threshold: list[int]
    static_threshold: list[int]
    no_one_duration_s: int  # how long the radar keeps reporting after a target is lost

    def effective_thresholds(self) -> tuple[list[int], list[int]]:
        """Thresholds with unused gates set to 101: no energy reaches them."""
        mov = [t if g <= self.max_moving_gate else UNUSED_GATE_THRESHOLD
               for g, t in enumerate(self.moving_threshold)]
        sta = [t if g <= self.max_static_gate else UNUSED_GATE_THRESHOLD
               for g, t in enumerate(self.static_threshold)]
        return mov, sta


# Above any energy the radar reports (0..100): marks a gate it does not use.
UNUSED_GATE_THRESHOLD = 101


def parse_params(data: bytes) -> RadarParams:
    """Parse the data of a read-parameters ack (after its status word).

    Layout (checked against the `ld2410` 1.1.1 PyPI library's offsets, which
    count from the frame header: 10 + i there is data[i] here):
    AA, N, max moving gate, max static gate, N+1 moving thresholds,
    N+1 static thresholds, no-one duration (u16 LE, seconds).
    """
    if len(data) < 4 or data[0] != REPORT_HEAD:
        raise FrameError("parameter reply has no AA head")
    n = data[1]
    need = 4 + 2 * (n + 1) + 2
    if len(data) < need:
        raise FrameError(f"parameter reply short: {len(data)} < {need}")
    mov = list(data[4 : 5 + n])
    sta = list(data[5 + n : 6 + 2 * n])
    (duration,) = struct.unpack_from("<H", data, 6 + 2 * n)
    return RadarParams(n, data[2], data[3], mov, sta, duration)


def encode_params_ack(params: RadarParams, status: int = 0) -> bytes:
    """Frame a read-parameters ack as the radar would (for tests and simulators)."""
    data = bytes([REPORT_HEAD, params.max_gate, params.max_moving_gate, params.max_static_gate])
    data += bytes(params.moving_threshold) + bytes(params.static_threshold)
    data += struct.pack("<H", params.no_one_duration_s)
    return encode_ack(CMD_READ_PARAMS, status, data)


def encode_report(report: RadarReport) -> bytes:
    """Frame a report as the radar would send it (for tests and simulators)."""
    body = bytes(
        [
            REPORT_TYPE_ENGINEERING if report.engineering else REPORT_TYPE_BASIC,
            REPORT_HEAD,
            report.target_state,
        ]
    )
    body += struct.pack(
        "<HBHBH",
        report.moving_distance_cm,
        report.moving_energy,
        report.static_distance_cm,
        report.static_energy,
        report.detection_distance_cm,
    )
    if report.engineering:
        body += bytes([report.max_moving_gate or 0, report.max_static_gate or 0])
        body += bytes(report.moving_gate_energy) + bytes(report.static_gate_energy)
        body += report.extra
    body += bytes([REPORT_END, REPORT_CHECK])
    return REPORT_HEADER + struct.pack("<H", len(body)) + body + REPORT_TAIL


def encode_ack(command: int, status: int = 0, data: bytes = b"") -> bytes:
    """Frame an ack as the radar would send it (for tests and simulators)."""
    body = struct.pack("<HH", command | ACK_BIT, status) + data
    return COMMAND_HEADER + struct.pack("<H", len(body)) + body + COMMAND_TAIL


class FrameError(ValueError):
    """A frame was well delimited but its contents did not parse."""


def parse_report_payload(payload: bytes) -> RadarReport:
    """Parse the bytes between a report's length field and its tail."""
    if len(payload) < BASIC_PAYLOAD_LENGTH:
        raise FrameError(f"report too short ({len(payload)} bytes)")
    rtype, head = payload[0], payload[1]
    if rtype not in (REPORT_TYPE_BASIC, REPORT_TYPE_ENGINEERING):
        raise FrameError(f"unknown report type 0x{rtype:02X}")
    if head != REPORT_HEAD or payload[-2] != REPORT_END or payload[-1] != REPORT_CHECK:
        raise FrameError("report head/end/check bytes wrong")

    state = payload[2]
    mov_d, mov_e, sta_d, sta_e, det_d = struct.unpack_from("<HBHBH", payload, 3)
    report = RadarReport(state, mov_d, mov_e, sta_d, sta_e, det_d)

    if rtype == REPORT_TYPE_ENGINEERING:
        eng = payload[11:-2]  # after detection distance, before 55 00
        if len(eng) < 2:
            raise FrameError("engineering report has no gate data")
        n_mov, n_sta = eng[0], eng[1]
        need = 2 + (n_mov + 1) + (n_sta + 1)
        if len(eng) < need:
            raise FrameError(f"engineering report short: {len(eng)} < {need}")
        report.engineering = True
        report.max_moving_gate = n_mov
        report.max_static_gate = n_sta
        report.moving_gate_energy = list(eng[2 : 3 + n_mov])
        report.static_gate_energy = list(eng[3 + n_mov : need])
        report.extra = bytes(eng[need:])
    return report


def parse_ack_payload(payload: bytes) -> CommandAck:
    if len(payload) < 4:
        raise FrameError(f"ack too short ({len(payload)} bytes)")
    word, status = struct.unpack_from("<HH", payload, 0)
    return CommandAck(word & ~ACK_BIT, status, bytes(payload[4:]))


class FrameParser:
    """Incremental parser: feed it notification chunks, get frames back.

    BLE notifications need not line up with frames, so bytes are buffered
    until a whole frame is present. Junk before a header, a bad tail or an
    implausible length makes the parser skip one byte and look for the next
    header, so it recovers from a dropped or corrupted notification.
    """

    def __init__(self) -> None:
        self._buf = bytearray()
        self.bad_frames = 0  # delimited wrongly or failed to parse
        self.skipped_bytes = 0  # junk dropped while looking for a header

    def feed(self, data: bytes) -> list[RadarReport | CommandAck]:
        self._buf += data
        out: list[RadarReport | CommandAck] = []
        while True:
            start = self._find_header()
            if start < 0:
                # Keep a possible partial header at the end.
                keep = len(REPORT_HEADER) - 1
                if len(self._buf) > keep:
                    self.skipped_bytes += len(self._buf) - keep
                    del self._buf[: len(self._buf) - keep]
                return out
            if start:
                self.skipped_bytes += start
                del self._buf[:start]

            is_report = self._buf.startswith(REPORT_HEADER)
            tail = REPORT_TAIL if is_report else COMMAND_TAIL
            if len(self._buf) < 6:
                return out
            (length,) = struct.unpack_from("<H", self._buf, 4)
            if length > MAX_FRAME_LENGTH:
                self._resync()
                continue
            end = 6 + length + len(tail)
            if len(self._buf) < end:
                return out
            if self._buf[6 + length : end] != tail:
                self._resync()
                continue

            payload = bytes(self._buf[6 : 6 + length])
            del self._buf[:end]
            try:
                out.append(
                    parse_report_payload(payload) if is_report else parse_ack_payload(payload)
                )
            except FrameError:
                self.bad_frames += 1

    def _find_header(self) -> int:
        a = self._buf.find(REPORT_HEADER)
        b = self._buf.find(COMMAND_HEADER)
        if a < 0:
            return b
        if b < 0:
            return a
        return min(a, b)

    def _resync(self) -> None:
        self.bad_frames += 1
        self.skipped_bytes += 1
        del self._buf[:1]
