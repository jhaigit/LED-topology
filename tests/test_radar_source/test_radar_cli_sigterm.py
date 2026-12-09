"""SIGTERM (how systemd stops the service) must close the radar's BLE link.

If the process just dies, BlueZ keeps the radar connected with no-one
reading it; a connected radar stops advertising, and the restarted service
never finds it (3pi, 2026-12-09, after `systemctl restart`). The real CLI
runs in a subprocess against a stand-in `bleak` that writes "disconnect" to
a file when the link is closed.
"""

import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

FAKE_BLEAK = textwrap.dedent(
    '''
    """Stand-in bleak for the SIGTERM test: acks commands, sends reports."""
    import asyncio
    import os

    from ltp_radar_source import ld2410

    LOG = os.environ["FAKE_BLEAK_LOG"]
    REPORT = ld2410.RadarReport(
        ld2410.STATE_MOVING, 150, 70, 0, 0, 150, True, 8, 8, [10] * 9, [5] * 9, b"\\x00\\x00"
    )


    def note(what):
        with open(LOG, "a") as f:
            f.write(what + "\\n")


    class _Device:
        name = "HLK-LD2410_TEST"
        address = "AA:BB:CC:DD:EE:FF"


    class BleakScanner:
        @staticmethod
        async def find_device_by_address(address, timeout=10.0):
            return _Device

        @staticmethod
        async def find_device_by_filter(match, timeout=10.0):
            return _Device


    class BleakClient:
        def __init__(self, device, disconnected_callback=None):
            self._notify = None
            self._task = None

        async def connect(self):
            note("connect")

        async def start_notify(self, char, cb):
            self._notify = cb

        async def write_gatt_char(self, char, data, response=None):
            word = int.from_bytes(data[6:8], "little")
            self._notify(None, bytearray(ld2410.encode_ack(word, 0)))
            if word == ld2410.CMD_BT_PASSWORD and self._task is None:
                self._task = asyncio.ensure_future(self._reports())

        async def _reports(self):
            while True:
                await asyncio.sleep(0.05)
                self._notify(None, bytearray(ld2410.encode_report(REPORT)))

        async def disconnect(self):
            if self._task:
                self._task.cancel()
            note("disconnect")
    '''
)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_sigterm_closes_the_radar_link(tmp_path):
    fake = tmp_path / "fake"
    (fake / "bleak").mkdir(parents=True)
    (fake / "bleak" / "__init__.py").write_text(FAKE_BLEAK)
    log = tmp_path / "bleak.log"
    log.touch()
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(fake), os.environ.get("PYTHONPATH", "")]),
        "FAKE_BLEAK_LOG": str(log),
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "ltp_radar_source", "-a", "AA:BB:CC:DD:EE:FF", "-n", "SIGTERM test"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        # Wait until the link is up and streaming.
        end = time.monotonic() + 20
        while "connect" not in log.read_text().split() and time.monotonic() < end:
            assert proc.poll() is None, proc.stdout.read()
            time.sleep(0.05)
        assert "connect" in log.read_text().split(), "link never connected"
        time.sleep(0.5)
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert proc.returncode == 0, out
    assert Path(log).read_text().split() == ["connect", "disconnect"], out
    assert "SIGTERM: closing the radar link" in out
