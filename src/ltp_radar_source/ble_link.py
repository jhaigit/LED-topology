"""Bluetooth LE link to an HLK-LD2410C, run in its own thread.

The link owns a private asyncio loop in a background thread, so BLE scans,
connects and timeouts never stall the source's render loop or its zeroconf
keep-alives (the same reason the thermal source reads its sensor in a
thread). Every report is handed to a callback from that thread.

Life of a connection:
  find the radar (by address, or by advertised name prefix); a pinned radar
    that BlueZ still holds connected from a dead process is disconnected
    first (a connected radar does not advertise, so no scan finds it)
  -> connect, subscribe to FFF1 notifications
  -> send the Bluetooth password (the radar sends nothing until unlocked)
  -> enable config, read the gate thresholds, engineering mode on, end config
  -> stream reports until disconnected, stopped, or silent too long
then back off and start again.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from ltp_radar_source import ld2410

logger = logging.getLogger(__name__)

# GATT characteristics of the radar's transparent UART service (0xFFF0).
CHAR_NOTIFY = "0000fff1-0000-1000-8000-00805f9b34fb"
CHAR_WRITE = "0000fff2-0000-1000-8000-00805f9b34fb"

# What an LD2410B/C advertises as its name ("HLK-LD2410_ABCD").
DEFAULT_NAME_PREFIX = "HLK-LD2410"

# How long one scan for the radar lasts before trying again.
SCAN_TIMEOUT_S = 10.0
# How long to wait for the radar to ack one command.
ACK_TIMEOUT_S = 2.0
# The radar reports about 10 times a second; this long with no report means
# the link is dead even if BlueZ has not noticed yet.
DATA_TIMEOUT_S = 5.0
# Reconnect backoff: first wait, then doubled per failure up to the cap.
BACKOFF_FIRST_S = 1.0
BACKOFF_MAX_S = 30.0
# How long to give BlueZ to answer when releasing a stale connection.
RELEASE_TIMEOUT_S = 10.0

# Extra time allowed on top of a scan before giving up on it. With no
# bluetoothd running, D-Bus spends 25 s trying to start it before bleak
# raises (seen in the dev VM, 2026-12-08); this bounds any other stall.
BLUEZ_GRACE_S = 30.0


@dataclass
class LinkStats:
    state: str = "idle"  # idle, scanning, connecting, unlocking, streaming, backoff, stopped
    connects: int = 0
    stale_released: int = 0  # times BlueZ held the radar from a dead process
    reports: int = 0
    acks: int = 0
    bad_frames: int = 0
    password_refused: int = 0
    params: ld2410.RadarParams | None = None  # last thresholds read from the radar
    last_report_time: float = 0.0  # time.monotonic()
    last_error: str = ""
    device: str = ""
    backoff_s: float = 0.0  # the wait before the next attempt, while in backoff


class RadarLink:
    """Keeps a BLE connection to one LD2410C and forwards its reports."""

    def __init__(
        self,
        on_report: Callable[[ld2410.RadarReport], None],
        on_params: Callable[[ld2410.RadarParams], None] | None = None,
        address: str | None = None,
        name_prefix: str = DEFAULT_NAME_PREFIX,
        password: str = ld2410.DEFAULT_PASSWORD,
        engineering: bool = True,
        scan_timeout: float = SCAN_TIMEOUT_S,
        ack_timeout: float = ACK_TIMEOUT_S,
        data_timeout: float = DATA_TIMEOUT_S,
        backoff_first: float = BACKOFF_FIRST_S,
        backoff_max: float = BACKOFF_MAX_S,
        release_stale: Callable[[str], Awaitable[bool]] | None = None,
    ):
        # Validate now, not on the first connect in another thread.
        self._password_cmd = ld2410.password_command(password)
        self._on_report = on_report
        self._on_params = on_params
        self._address = address
        self._name_prefix = name_prefix
        self._engineering = engineering
        self._scan_timeout = scan_timeout
        self._ack_timeout = ack_timeout
        self._data_timeout = data_timeout
        self._backoff_first = backoff_first
        self._backoff_max = backoff_max
        self._release_stale = release_stale or release_stale_connection

        self.stats = LinkStats()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._stop_requested = threading.Event()

    # --- thread control ---------------------------------------------------

    def start(self) -> None:
        self._stop_requested.clear()
        self._thread = threading.Thread(target=self._thread_main, daemon=True, name="ld2410-ble")
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_requested.set()
        loop, stop = self._loop, self._stop
        if loop is not None and stop is not None:
            try:
                loop.call_soon_threadsafe(stop.set)
            except RuntimeError:
                pass  # loop already closed
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    def _thread_main(self) -> None:
        try:
            asyncio.run(self._main())
        except Exception:
            logger.exception("LD2410 BLE thread failed")
        self.stats.state = "stopped"

    # --- the connection loop ------------------------------------------------

    async def _main(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stop = asyncio.Event()
        if self._stop_requested.is_set():
            return
        backoff = self._backoff_first
        while not self._stop.is_set():
            # Counted here, not taken from the session's return value: a
            # working link almost always ends by raising (the radar went
            # silent or disconnected), and that must still count as having
            # streamed, or the wait grows with every drop of a good link up
            # to the 30 s cap (found from a 3pi power-cut log, 2026-12-09).
            reports_before = self.stats.reports
            try:
                await self._until_stopped(self._session())
            except Exception as e:  # bleak raises many kinds; all mean "retry"
                self.stats.last_error = f"{type(e).__name__}: {e}"
                logger.warning(f"LD2410 link: {self.stats.last_error}")
            if self._stop.is_set():
                break
            streamed = self.stats.reports > reports_before
            # A session that delivered data was a working link: start the
            # backoff over. Repeated failures back off further.
            backoff = self._backoff_first if streamed else min(backoff * 2, self._backoff_max)
            self.stats.backoff_s = backoff
            self.stats.state = "backoff"
            await self._sleep(backoff)

    async def _until_stopped(self, coro) -> bool:
        """Run a session, cancelling it (scan, connect, anything) on stop."""
        assert self._stop is not None
        session = asyncio.ensure_future(coro)
        stopper = asyncio.ensure_future(self._stop.wait())
        await asyncio.wait({session, stopper}, return_when=asyncio.FIRST_COMPLETED)
        stopper.cancel()
        if not session.done():
            session.cancel()
            try:
                await session
            except BaseException:
                pass
            return False
        return session.result()

    async def _sleep(self, seconds: float) -> None:
        """Sleep, but wake at once if asked to stop."""
        assert self._stop is not None
        try:
            await asyncio.wait_for(self._stop.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    async def _find(self):
        from bleak import BleakScanner

        self.stats.state = "scanning"
        limit = self._scan_timeout + BLUEZ_GRACE_S
        if self._address:
            return await asyncio.wait_for(
                BleakScanner.find_device_by_address(self._address, timeout=self._scan_timeout),
                limit,
            )
        prefix = self._name_prefix

        def match(device, adv) -> bool:
            name = adv.local_name or device.name or ""
            return name.startswith(prefix)

        return await asyncio.wait_for(
            BleakScanner.find_device_by_filter(match, timeout=self._scan_timeout), limit
        )

    async def _released_stale(self) -> bool:
        """Disconnect the pinned radar if BlueZ still holds it; True if it did.

        BlueZ keeps a connection open after the process that made it dies
        (SIGKILL, a crash, or an old version stopped by systemd without
        closing the link: 3pi, 2026-12-09). The radar then stops advertising
        and no scan finds it until `bluetoothctl disconnect`. Only done for a
        pinned address, so a radar matched by name and used by another
        program here is never taken from it.
        """
        assert self._address is not None
        try:
            released = await asyncio.wait_for(
                self._release_stale(self._address), RELEASE_TIMEOUT_S
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"LD2410: could not check BlueZ for a stale link: no answer in {RELEASE_TIMEOUT_S:.0f} s"
            )
            return False
        except Exception as e:
            logger.warning(f"LD2410: could not check BlueZ for a stale link: {type(e).__name__}: {e}")
            return False
        if released:
            self.stats.stale_released += 1
            logger.warning(
                f"LD2410: BlueZ still held {self._address} connected (left by a process "
                "that did not close it); disconnected it, scanning again"
            )
        return released

    async def _session(self) -> bool:
        """One connection, start to end. Returns True if any report arrived."""
        from bleak import BleakClient

        device = await self._find()
        if device is None and self._address and await self._released_stale():
            device = await self._find()
        if device is None:
            what = self._address or f"a device named {self._name_prefix}*"
            raise RuntimeError(f"radar not found ({what})")
        label = f"{device.name or '?'} [{device.address}]"
        self.stats.device = label

        parser = ld2410.FrameParser()
        acks: asyncio.Queue[ld2410.CommandAck] = asyncio.Queue()
        disconnected = asyncio.Event()
        reports_before = self.stats.reports
        bad_before = self.stats.bad_frames

        def on_notify(_char, data: bytearray) -> None:
            for frame in parser.feed(bytes(data)):
                if isinstance(frame, ld2410.RadarReport):
                    self.stats.reports += 1
                    self.stats.last_report_time = time.monotonic()
                    try:
                        self._on_report(frame)
                    except Exception:
                        logger.exception("LD2410 report callback failed")
                else:
                    self.stats.acks += 1
                    acks.put_nowait(frame)
            self.stats.bad_frames = bad_before + parser.bad_frames

        self.stats.state = "connecting"
        logger.info(f"LD2410: connecting to {label}")
        client = BleakClient(device, disconnected_callback=lambda _c: disconnected.set())
        await client.connect()
        try:
            self.stats.connects += 1
            await client.start_notify(CHAR_NOTIFY, on_notify)

            self.stats.state = "unlocking"
            ack = await self._command(client, acks, self._password_cmd, ld2410.CMD_BT_PASSWORD)
            if ack is not None and not ack.ok:
                self.stats.password_refused += 1
                raise RuntimeError("radar refused the Bluetooth password")
            await self._command(
                client, acks, ld2410.enable_config_command(), ld2410.CMD_ENABLE_CONFIG
            )
            # The gate thresholds say which energies the radar itself counts
            # as a target; read on every connection, as they can be changed
            # in the HLKRadarTool app.
            ack = await self._command(
                client, acks, ld2410.read_params_command(), ld2410.CMD_READ_PARAMS
            )
            self._take_params(ack)
            if self._engineering:
                # Engineering mode adds per-gate energies to every report.
                # The setting is not kept over a radar power cycle, so it is
                # asked for on every connection.
                await self._command(
                    client, acks, ld2410.engineering_command(True), ld2410.CMD_ENGINEERING_ON
                )
            await self._command(client, acks, ld2410.end_config_command(), ld2410.CMD_END_CONFIG)

            self.stats.state = "streaming"
            logger.info(f"LD2410: streaming from {label}")
            await self._watch(disconnected)
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass
        return self.stats.reports > reports_before

    def _take_params(self, ack: ld2410.CommandAck | None) -> None:
        if ack is None or not ack.ok:
            logger.warning("LD2410: could not read the gate thresholds")
            return
        try:
            params = ld2410.parse_params(ack.data)
        except ld2410.FrameError as e:
            logger.warning(f"LD2410: gate thresholds unreadable: {e} ({ack.data.hex()})")
            return
        self.stats.params = params
        logger.info(
            f"LD2410: thresholds moving {params.moving_threshold} "
            f"(to gate {params.max_moving_gate}), static {params.static_threshold} "
            f"(to gate {params.max_static_gate}), no-one {params.no_one_duration_s} s"
        )
        if self._on_params is not None:
            try:
                self._on_params(params)
            except Exception:
                logger.exception("LD2410 params callback failed")

    async def _command(self, client, acks, frame: bytes, command: int):
        """Send one command and wait for its ack. Returns None on no ack.

        A missing ack is logged, not fatal: some radar firmware answers the
        password command only by starting to report.
        """
        await client.write_gatt_char(CHAR_WRITE, frame, response=False)
        deadline = time.monotonic() + self._ack_timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                logger.warning(f"LD2410: no ack for command 0x{command:04X}")
                return None
            try:
                ack = await asyncio.wait_for(acks.get(), left)
            except asyncio.TimeoutError:
                continue
            if ack.command == command:
                if not ack.ok:
                    logger.warning(
                        f"LD2410: command 0x{command:04X} failed, status 0x{ack.status:04X}"
                    )
                return ack

    async def _watch(self, disconnected: asyncio.Event) -> None:
        """Return when stopped, disconnected, or the radar falls silent."""
        assert self._stop is not None
        started = time.monotonic()
        while not self._stop.is_set() and not disconnected.is_set():
            await self._sleep(0.5)
            last = max(self.stats.last_report_time, started)
            if time.monotonic() - last > self._data_timeout:
                raise RuntimeError(f"no report for {self._data_timeout:.0f} s")
        if disconnected.is_set() and not self._stop.is_set():
            raise RuntimeError("radar disconnected")


async def release_stale_connection(address: str) -> bool:
    """If BlueZ has the device at `address` connected, disconnect it.

    Asks BlueZ over the system D-Bus with dbus-fast (bleak's own D-Bus
    library on Linux). Returns True if a connection was found and closed,
    False if there was none, or no BlueZ/dbus-fast here.
    """
    try:
        from dbus_fast import BusType, Message, MessageType
        from dbus_fast.aio import MessageBus
    except ImportError:
        return False
    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    try:
        reply = await bus.call(
            Message(
                destination="org.bluez",
                path="/",
                interface="org.freedesktop.DBus.ObjectManager",
                member="GetManagedObjects",
            )
        )
        if reply.message_type == MessageType.ERROR:
            raise RuntimeError(f"BlueZ: {reply.error_name} {reply.body}")
        released = False
        # One entry per adapter that has seen the radar; check them all.
        for path, interfaces in reply.body[0].items():
            dev = interfaces.get("org.bluez.Device1")
            if not dev or "Address" not in dev:
                continue
            if dev["Address"].value.upper() != address.upper():
                continue
            if not (dev.get("Connected") and dev["Connected"].value):
                continue
            reply = await bus.call(
                Message(
                    destination="org.bluez",
                    path=path,
                    interface="org.bluez.Device1",
                    member="Disconnect",
                )
            )
            if reply.message_type == MessageType.ERROR:
                raise RuntimeError(f"BlueZ Disconnect: {reply.error_name} {reply.body}")
            released = True
        return released
    finally:
        bus.disconnect()


async def scan(timeout: float = SCAN_TIMEOUT_S, name_prefix: str = DEFAULT_NAME_PREFIX):
    """List nearby LD2410 radars as (address, name, rssi)."""
    from bleak import BleakScanner

    found = await asyncio.wait_for(
        BleakScanner.discover(timeout=timeout, return_adv=True), timeout + BLUEZ_GRACE_S
    )
    out = []
    for device, adv in found.values():
        name = adv.local_name or device.name or ""
        if name.startswith(name_prefix):
            out.append((device.address, name, adv.rssi))
    return sorted(out, key=lambda t: -t[2])
