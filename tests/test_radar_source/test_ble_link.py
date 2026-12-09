"""RadarLink against a fake bleak: handshake, streaming, reconnects, stop.

No Bluetooth hardware here, so a stand-in `bleak` module plays the radar: it
acks commands the way an LD2410C does and pushes reports on a timer. What it
cannot show is real BlueZ behaviour (pairing, dropped notifications, a radar
already held by the phone app); that waits for the board.
"""

import asyncio
import sys
import threading
import time
import types

import pytest

from ltp_radar_source import ld2410
from ltp_radar_source.ble_link import CHAR_NOTIFY, CHAR_WRITE, RadarLink

PARAMS = ld2410.RadarParams(
    8, 8, 8, [50, 50, 40, 30, 20, 15, 15, 15, 15], [0, 0, 40, 40, 30, 30, 20, 20, 20], 5
)
REPORT = ld2410.RadarReport(
    ld2410.STATE_MOVING, 150, 70, 0, 0, 150, True, 8, 8, [10] * 9, [5] * 9, b"\x00\x00"
)


class FakeRadar:
    """The radar's behaviour, shared by every fake client connection."""

    def __init__(self, password="HiLink", report_period=0.02, silent=False, drop_after=None):
        self.password = password
        self.report_period = report_period
        self.silent = silent  # unlock, then never report
        self.drop_after = drop_after  # disconnect after this many reports
        self.params_status = 0  # status of the read-parameters ack
        self.found = True
        self.writes: list[bytes] = []
        self.connections = 0
        self.lock = threading.Lock()

    def module(self):
        radar = self

        class Device:
            name = "HLK-LD2410_TEST"
            address = "AA:BB:CC:DD:EE:FF"

        class Adv:
            local_name = "HLK-LD2410_TEST"
            rssi = -50

        class BleakScanner:
            @staticmethod
            async def find_device_by_filter(match, timeout=10.0):
                await asyncio.sleep(0.01)
                if radar.found and match(Device, Adv):
                    return Device
                await asyncio.sleep(timeout)
                return None

            @staticmethod
            async def find_device_by_address(address, timeout=10.0):
                return Device if radar.found and address == Device.address else None

        class BleakClient:
            def __init__(self, device, disconnected_callback=None):
                self._on_disc = disconnected_callback
                self._notify = None
                self._unlocked = False
                self._task = None
                self.is_connected = False

            async def connect(self):
                radar.connections += 1
                self.is_connected = True

            async def start_notify(self, char, cb):
                assert char == CHAR_NOTIFY
                self._notify = cb

            async def write_gatt_char(self, char, data, response=None):
                assert char == CHAR_WRITE
                radar.writes.append(bytes(data))
                word = int.from_bytes(data[6:8], "little")
                if word == ld2410.CMD_BT_PASSWORD:
                    ok = data[8:14] == radar.password.encode()
                    self._send(ld2410.encode_ack(word, 0 if ok else 1))
                    if ok:
                        self._unlocked = True
                        self._task = asyncio.ensure_future(self._report_loop())
                elif self._unlocked and word == ld2410.CMD_READ_PARAMS:
                    self._send(ld2410.encode_params_ack(PARAMS, radar.params_status))
                elif self._unlocked:
                    self._send(ld2410.encode_ack(word, 0))

            def _send(self, frame):
                # Split each frame over two notifications, as BLE may.
                self._notify(None, bytearray(frame[:7]))
                self._notify(None, bytearray(frame[7:]))

            async def _report_loop(self):
                n = 0
                while self.is_connected:
                    await asyncio.sleep(radar.report_period)
                    if radar.silent:
                        continue
                    self._send(ld2410.encode_report(REPORT))
                    n += 1
                    if radar.drop_after and n >= radar.drop_after:
                        self.is_connected = False
                        self._on_disc(self)
                        return

            async def disconnect(self):
                self.is_connected = False
                if self._task:
                    self._task.cancel()

        return types.SimpleNamespace(BleakScanner=BleakScanner, BleakClient=BleakClient)


@pytest.fixture
def radar(monkeypatch):
    r = FakeRadar()
    monkeypatch.setitem(sys.modules, "bleak", r.module())
    return r


def make_link(reports, **kw):
    kw.setdefault("on_params", None)
    kw = {
        "scan_timeout": 0.5,
        "ack_timeout": 0.5,
        "data_timeout": 0.5,
        "backoff_first": 0.05,
        "backoff_max": 0.1,
        **kw,
    }
    return RadarLink(reports.append, **kw)


def wait_for(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def commands(radar):
    return [int.from_bytes(w[6:8], "little") for w in radar.writes]


def test_unlocks_sets_engineering_and_streams(radar):
    reports = []
    link = make_link(reports)
    link.start()
    try:
        assert wait_for(lambda: len(reports) >= 5)
    finally:
        link.stop()
    assert commands(radar)[:5] == [
        ld2410.CMD_BT_PASSWORD,
        ld2410.CMD_ENABLE_CONFIG,
        ld2410.CMD_READ_PARAMS,
        ld2410.CMD_ENGINEERING_ON,
        ld2410.CMD_END_CONFIG,
    ]
    assert link.stats.params == PARAMS
    assert radar.writes[0] == ld2410.password_command("HiLink")
    assert reports[0] == REPORT
    assert link.stats.connects == 1 and link.stats.bad_frames == 0
    assert link.stats.device == "HLK-LD2410_TEST [AA:BB:CC:DD:EE:FF]"
    assert link.stats.state == "stopped"


def test_reconnects_after_disconnect(radar):
    radar.drop_after = 3
    reports = []
    link = make_link(reports)
    link.start()
    try:
        assert wait_for(lambda: radar.connections >= 3 and len(reports) >= 7)
    finally:
        link.stop()
    # Every connection unlocked again before data flowed.
    assert commands(radar).count(ld2410.CMD_BT_PASSWORD) == radar.connections


def record_backoffs(link):
    """Wrap the link's sleep to record every reconnect wait it takes."""
    waits = []
    sleep = link._sleep

    async def recording_sleep(seconds):
        if link.stats.state == "backoff":
            waits.append(seconds)
        await sleep(seconds)

    link._sleep = recording_sleep
    return waits


def test_backoff_starts_over_after_a_link_that_streamed(radar):
    # A working link ends by raising ("radar disconnected"); that must not
    # count as a failure, or the wait creeps up to the cap over a day of
    # drops.
    radar.drop_after = 3
    link = make_link([], backoff_first=0.05, backoff_max=10.0)
    waits = record_backoffs(link)
    link.start()
    try:
        assert wait_for(lambda: len(waits) >= 4)
    finally:
        link.stop()
    assert waits[:4] == [0.05] * 4


def test_backoff_after_streaming_then_silence_is_the_first_wait(radar):
    # A radar losing power: reports stop and the link sees silence.
    reports = []
    link = make_link(reports, backoff_first=0.05, backoff_max=10.0)
    waits = record_backoffs(link)
    link.start()
    try:
        assert wait_for(lambda: len(reports) >= 3)
        radar.silent = True
        assert wait_for(lambda: len(waits) >= 2)
    finally:
        link.stop()
    # First wait after the streaming link died is the short one; then the
    # silent sessions that follow back off.
    assert waits[0] == 0.05
    assert waits[1] == 0.1
    assert "no report" in link.stats.last_error


def test_wrong_password_is_reported_and_retried(radar):
    radar.password = "Secret"
    reports = []
    link = make_link(reports)  # sends the factory password
    link.start()
    try:
        assert wait_for(lambda: link.stats.password_refused >= 2)
    finally:
        link.stop()
    assert reports == []
    assert "password" in link.stats.last_error
    assert ld2410.CMD_ENGINEERING_ON not in commands(radar)


def test_custom_password_is_sent(radar):
    radar.password = "Secret"
    reports = []
    link = make_link(reports, password="Secret")
    link.start()
    try:
        assert wait_for(lambda: len(reports) >= 2)
    finally:
        link.stop()


def test_silent_radar_is_dropped_and_reconnected(radar):
    radar.silent = True
    link = make_link([])
    link.start()
    try:
        assert wait_for(lambda: radar.connections >= 2)
    finally:
        link.stop()
    assert "no report" in link.stats.last_error


def test_stop_during_a_long_scan_is_prompt(radar):
    radar.found = False
    link = make_link([], scan_timeout=30.0)
    link.start()
    time.sleep(0.2)
    t0 = time.monotonic()
    link.stop()
    assert time.monotonic() - t0 < 1.0
    assert link.stats.state == "stopped"


def test_bad_password_rejected_before_starting():
    with pytest.raises(ValueError):
        RadarLink(lambda r: None, password="short")


def test_thresholds_are_passed_on(radar):
    got = []
    link = make_link([], on_params=got.append)
    link.start()
    try:
        assert wait_for(lambda: got)
    finally:
        link.stop()
    assert got[0] == PARAMS


def test_streams_even_if_thresholds_cannot_be_read(radar):
    radar.params_status = 1
    reports, got = [], []
    link = make_link(reports, on_params=got.append)
    link.start()
    try:
        assert wait_for(lambda: len(reports) >= 3)
    finally:
        link.stop()
    assert got == [] and link.stats.params is None
