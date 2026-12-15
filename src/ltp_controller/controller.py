"""Core controller with discovery aggregation and device management."""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable
from uuid import UUID, uuid4

from libltp import (
    ControlClient,
    ControllerAdvertiser,
    DiscoveredDevice,
    Message,
    MessageType,
    ServiceBrowser,
    capability_request,
    control_get,
    control_set,
)
from libltp.types import SERVICE_TYPE_FLEET, SERVICE_TYPE_SINK, SERVICE_TYPE_SOURCE
from ltp_controller.sink_group import SinkGroupManager

# Avoid circular import
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ltp_controller.sink_connection_pool import SinkConnectionPool

logger = logging.getLogger(__name__)


@dataclass
class DeviceState:
    """Extended state for a discovered device."""

    device: DiscoveredDevice
    first_seen: datetime = field(default_factory=datetime.now)
    last_seen: datetime = field(default_factory=datetime.now)
    online: bool = True
    backend_connected: bool | None = None
    capabilities: dict[str, Any] | None = None
    controls: dict[str, Any] | None = None
    control_values: dict[str, Any] = field(default_factory=dict)
    # Layer 2 claim state: none|owned|held|unkeyed|error (proposal Layer 2).
    # "none" = device is not auth-gated or we haven't attempted a claim.
    auth_state: str = "none"
    # Stable ID that persists across device restarts
    _stable_id: str | None = field(default=None, repr=False)
    # Track consecutive failures before marking offline
    _consecutive_failures: int = field(default=0, repr=False)

    @property
    def id(self) -> str:
        """Get device ID as string (stable across restarts)."""
        # Use stable ID if set, otherwise use device's current ID
        if self._stable_id:
            return self._stable_id
        if self.device.device_id:
            return str(self.device.device_id)
        return self.device.name

    def set_stable_id(self) -> None:
        """Lock in the current device ID as the stable ID."""
        if self._stable_id is None:
            self._stable_id = self.id

    @property
    def name(self) -> str:
        """Get display name."""
        return self.device.display_name

    @property
    def description(self) -> str:
        """Get description."""
        return self.device.description

    @property
    def host(self) -> str:
        """Get host address.

        Prefers resolved IP addresses over hostnames to avoid mDNS resolution
        issues when establishing connections.
        """
        if self.device.addresses:
            return self.device.addresses[0]
        # Keep .local suffix for mDNS resolution, just normalize trailing dot
        return self.device.host.rstrip(".")

    @property
    def port(self) -> int:
        """Get control port."""
        return self.device.port

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for API responses."""
        result = {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "host": self.host,
            "port": self.port,
            "online": self.online,
            "first_seen": self.first_seen.isoformat(),
            "last_seen": self.last_seen.isoformat(),
            "properties": self.device.properties,
            "capabilities": self.capabilities,
            "controls": self.controls,
            "control_values": self.control_values,
            "auth_state": self.auth_state,
        }
        if self.backend_connected is not None:
            result["backend_connected"] = self.backend_connected
        return result


DeviceCallback = Callable[[DeviceState, bool], None]  # device, is_added
DeviceIdCallback = Callable[[str, str], None]  # old_id, new_id

# A device's ID is locked to the value first seen so routes survive restarts
# of the many sinks that pick a random (uuid4) ID every run. A uuid5 ID is
# derived deterministically (the serial fleet's port + name), so a change in
# it is deliberate — e.g. a rename — and the controller adopts it.
DETERMINISTIC_UUID_VERSION = 5


class Controller:
    """Central controller for discovering and managing LTP devices."""

    def __init__(
        self,
        name: str = "ltp-controller",
        display_name: str = "LTP Controller",
        description: str = "Central routing controller",
        device_id: UUID | None = None,
        control_port: int = 0,
        health_check_interval: float = 30.0,
    ):
        self.name = name
        self.display_name = display_name
        self.description = description
        self.device_id = device_id or uuid4()
        self.control_port = control_port
        self.health_check_interval = health_check_interval

        self._browser: ServiceBrowser | None = None
        self._advertiser: ControllerAdvertiser | None = None
        self._sources: dict[str, DeviceState] = {}
        self._sinks: dict[str, DeviceState] = {}
        # Discovered serial-sink fleets (Phase 5.1), keyed by mDNS service name.
        self._fleets: dict[str, DiscoveredDevice] = {}
        self._running = False
        self._health_check_task: asyncio.Task | None = None

        # Several components follow device changes (connection pool, input
        # manager, ...), so these are listener lists, not a single callback.
        self._on_source_change: list[DeviceCallback] = []
        self._on_sink_change: list[DeviceCallback] = []
        self._on_device_id_change: list[DeviceIdCallback] = []
        self._connection_pool: "SinkConnectionPool | None" = None
        self._sink_group_manager = SinkGroupManager(self)

    def set_connection_pool(self, pool: "SinkConnectionPool") -> None:
        """Set the connection pool for shared sink connections."""
        self._connection_pool = pool
        pool.add_unsolicited_listener(self._handle_unsolicited_message)

    @property
    def fleets(self) -> list[DiscoveredDevice]:
        """Get all discovered serial-sink fleets."""
        return list(self._fleets.values())

    @property
    def sources(self) -> list[DeviceState]:
        """Get all discovered sources."""
        return list(self._sources.values())

    @property
    def sinks(self) -> list[DeviceState]:
        """Get all discovered sinks."""
        return list(self._sinks.values())

    @property
    def online_sources(self) -> list[DeviceState]:
        """Get online sources."""
        return [s for s in list(self._sources.values()) if s.online]

    @property
    def online_sinks(self) -> list[DeviceState]:
        """Get online sinks."""
        return [s for s in list(self._sinks.values()) if s.online]

    def purge_offline_sinks(self) -> int:
        """Remove all offline sinks. Returns count of removed sinks."""
        to_remove = [key for key, sink in self._sinks.items() if not sink.online]
        for key in to_remove:
            del self._sinks[key]
            logger.info(f"Purged offline sink: {key}")
        return len(to_remove)

    def purge_offline_sources(self) -> int:
        """Remove all offline sources. Returns count of removed sources."""
        to_remove = [key for key, src in self._sources.items() if not src.online]
        for key in to_remove:
            del self._sources[key]
            logger.info(f"Purged offline source: {key}")
        return len(to_remove)

    def on_source_change(self, callback: DeviceCallback) -> None:
        """Add a listener for source changes."""
        if callback not in self._on_source_change:
            self._on_source_change.append(callback)

    def on_sink_change(self, callback: DeviceCallback) -> None:
        """Add a listener for sink changes."""
        if callback not in self._on_sink_change:
            self._on_sink_change.append(callback)

    def _notify_device_change(self, state: DeviceState, is_online: bool) -> None:
        """Tell every source or sink listener; one failing listener must not
        stop the others hearing about the change."""
        if state.device.is_source:
            listeners = self._on_source_change
        elif state.device.is_sink:
            listeners = self._on_sink_change
        else:
            return
        for callback in list(listeners):
            try:
                callback(state, is_online)
            except Exception:
                logger.exception(f"Device change listener failed for {state.name}")

    def on_device_id_change(self, callback: DeviceIdCallback) -> None:
        """Add a listener called with (old_id, new_id) when a known device's
        stable ID changes, so anything holding the old ID can re-point it."""
        if callback not in self._on_device_id_change:
            self._on_device_id_change.append(callback)

    @property
    def sink_group_manager(self) -> SinkGroupManager:
        return self._sink_group_manager

    def get_sink_group(self, identifier: str):
        return self._sink_group_manager.get(identifier)

    def _on_device_discovered(self, device: DiscoveredDevice, is_added: bool) -> None:
        """Handle device discovery events."""
        if device.is_source:
            self._handle_source(device, is_added)
        elif device.is_sink:
            self._handle_sink(device, is_added)
        elif device.is_fleet:
            self._handle_fleet(device, is_added)

    def _handle_fleet(self, device: DiscoveredDevice, is_added: bool) -> None:
        """Track discovered serial-sink fleets (advertise-only; no capability
        fetch — the enrollment endpoint is contacted on demand)."""
        if is_added:
            self._fleets[device.name] = device
            logger.info(f"Fleet discovered: {device.display_name} ({device.host})")
        else:
            self._fleets.pop(device.name, None)
            logger.info(f"Fleet went offline: {device.name}")

    @staticmethod
    def _migrate_renamed_device(
        registry: dict[str, DeviceState], device: DiscoveredDevice, kind: str
    ) -> None:
        """Re-key an existing entry when a known device re-advertises under a
        new mDNS service name (device rename).

        Devices are keyed by service name, but the service name derives from
        the display name — so a rename would otherwise create a second entry
        that shares the old one's device UUID, leaving a stale ghost the
        sinks page shows and id-based lookups can grab until a manual purge.
        Reusing the existing state also preserves its stable id, first_seen,
        and control history. Works for either arrival order of the new
        advertisement vs. the old name's goodbye."""
        if not device.device_id:
            return
        for key, state in list(registry.items()):
            if key != device.name and state.device.device_id == device.device_id:
                registry[device.name] = registry.pop(key)
                logger.info(f"{kind} renamed: '{key}' -> '{device.name}' ({device.device_id})")
                return

    def _adopt_changed_device_id(self, state: DeviceState, kind: str) -> None:
        """Take the device's newly advertised ID if it is deterministic, and
        tell every holder of the old ID (routes, groups, rules, keys, ...)."""
        new = state.device.device_id
        if new is None or new.version != DETERMINISTIC_UUID_VERSION:
            return
        old_id, new_id = state.id, str(new)
        if old_id == new_id:
            return
        state._stable_id = new_id
        logger.info(f"{kind} ID changed: {state.name} {old_id} -> {new_id}")
        if state.device.is_sink:
            self._sink_group_manager.replace_sink_id(old_id, new_id)
        for callback in list(self._on_device_id_change):
            try:
                callback(old_id, new_id)
            except Exception:
                logger.exception(f"Device ID change listener failed ({old_id} -> {new_id})")

    def _handle_source(self, device: DiscoveredDevice, is_added: bool) -> None:
        """Handle source device changes."""
        device_key = device.name

        if is_added:
            self._migrate_renamed_device(self._sources, device, "Source")
            if device_key in self._sources:
                # Update existing
                state = self._sources[device_key]
                old_port = state.port
                was_offline = not state.online
                state.device = device
                self._adopt_changed_device_id(state, "Source")
                state.last_seen = datetime.now()
                state.online = True
                reason = (
                    "port changed"
                    if state.port != old_port
                    else "back online" if was_offline else "re-advertised"
                )
                logger.info(f"Source updated ({reason}): {state.name}")
                asyncio.create_task(self._fetch_device_info(state))
            else:
                # New source
                state = DeviceState(device=device)
                state.set_stable_id()  # Lock in the ID for route references
                self._sources[device_key] = state
                logger.info(f"Source discovered: {state.name} (ID: {state.id})")
                # Fetch capabilities async
                asyncio.create_task(self._fetch_device_info(state))

            self._notify_device_change(state, True)
        else:
            if device_key in self._sources:
                state = self._sources[device_key]
                state.online = False
                logger.info(f"Source went offline: {state.name}")
                self._notify_device_change(state, False)

    def _handle_sink(self, device: DiscoveredDevice, is_added: bool) -> None:
        """Handle sink device changes."""
        device_key = device.name

        if is_added:
            self._migrate_renamed_device(self._sinks, device, "Sink")
            if device_key in self._sinks:
                # Update existing
                state = self._sinks[device_key]
                old_port = state.port
                was_offline = not state.online
                state.device = device
                self._adopt_changed_device_id(state, "Sink")
                state.last_seen = datetime.now()
                state.online = True
                # Refetch capabilities on any re-advertisement (covers restart,
                # port change, and coming back online)
                reason = (
                    "port changed"
                    if state.port != old_port
                    else "back online" if was_offline else "re-advertised"
                )
                logger.info(f"Sink updated ({reason}): {state.name}")
                asyncio.create_task(self._fetch_device_info(state))
            else:
                # New sink
                state = DeviceState(device=device)
                state.set_stable_id()  # Lock in the ID for route references
                self._sinks[device_key] = state
                logger.info(f"Sink discovered: {state.name} (ID: {state.id})")
                # Fetch capabilities async
                asyncio.create_task(self._fetch_device_info(state))

            self._notify_device_change(state, True)
            self._sink_group_manager.on_member_sink_changed(state.id)
        else:
            if device_key in self._sinks:
                state = self._sinks[device_key]
                state.online = False
                logger.info(f"Sink went offline: {state.name}")
                self._notify_device_change(state, False)

    def _handle_unsolicited_message(self, sink_id: str, message: Message) -> None:
        """Handle unsolicited messages from sinks (via pool)."""
        if message.type == MessageType.CONTROL_CHANGED:
            values = message.data.get("values", {})
            if "__serial_connected__" in values:
                connected = values["__serial_connected__"]
                state = self.get_sink(sink_id)
                if state:
                    state.backend_connected = connected
                    logger.info(
                        f"Sink {state.name} serial {'connected' if connected else 'disconnected'}"
                    )
            # A sink also changes controls by itself (the serial sink switches
            # frame_buffer for a route): keep what the pages show in step.
            changed = {k: v for k, v in values.items() if not k.startswith("__")}
            if changed:
                state = self.get_sink(sink_id)
                if state:
                    state.control_values = {**state.control_values, **changed}

    async def _fetch_device_info(self, state: DeviceState) -> None:
        """Fetch capabilities and controls from a device."""
        try:
            # Use connection pool if available (for sinks)
            if self._connection_pool and state.device.is_sink:
                # Request capabilities
                cap_req = capability_request(0)
                cap_resp = await self._connection_pool.request(state.id, cap_req, timeout=5.0)
                if cap_resp and "device" in cap_resp.data:
                    state.capabilities = cap_resp.data["device"]
                    if "controls" in cap_resp.data["device"]:
                        state.controls = cap_resp.data["device"]["controls"]
                    backend = cap_resp.data["device"].get("backend", {})
                    if "connected" in backend:
                        state.backend_connected = backend["connected"]
                    logger.debug(f"Got capabilities from {state.name}")

                # Get control values
                if state.controls:
                    ctrl_req = control_get(0)
                    ctrl_resp = await self._connection_pool.request(state.id, ctrl_req, timeout=5.0)
                    if ctrl_resp and "values" in ctrl_resp.data:
                        state.control_values = ctrl_resp.data["values"]
                        logger.debug(f"Got control values from {state.name}")
            else:
                # Fallback to direct connection (for sources or when no pool)
                client = ControlClient(state.host, state.port)
                await client.connect()

                try:
                    # Request capabilities
                    cap_req = capability_request(0)
                    cap_resp = await client.request(cap_req, timeout=5.0)
                    if "device" in cap_resp.data:
                        state.capabilities = cap_resp.data["device"]
                        if "controls" in cap_resp.data["device"]:
                            state.controls = cap_resp.data["device"]["controls"]
                        logger.debug(f"Got capabilities from {state.name}")

                    # Get control values
                    if state.controls:
                        ctrl_req = control_get(0)
                        ctrl_resp = await client.request(ctrl_req, timeout=5.0)
                        if "values" in ctrl_resp.data:
                            state.control_values = ctrl_resp.data["values"]
                            logger.debug(f"Got control values from {state.name}")
                finally:
                    await client.close()

        except Exception as e:
            logger.warning(f"Failed to fetch info from {state.name}: {e}")

    async def _health_check_loop(self) -> None:
        """Periodically check device health by pinging via control channel."""
        while self._running:
            await asyncio.sleep(self.health_check_interval)

            all_devices = list(self._sources.values()) + list(self._sinks.values())
            for state in all_devices:
                await self._ping_device(state)

    async def _ping_device(self, state: DeviceState) -> None:
        """Ping a device to check if it's still online.

        Uses a simple TCP connect test rather than a full protocol exchange
        to minimize load on the device and reduce false positives.
        """
        # Require 5 consecutive failures before marking offline
        FAILURES_BEFORE_OFFLINE = 5

        try:
            # Simple TCP connect test - just verify the port is reachable
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(state.host, state.port),
                timeout=10.0,
            )
            writer.close()
            await writer.wait_closed()

            # Device responded - reset failure count and mark as online
            state._consecutive_failures = 0

            if not state.online:
                state.online = True
                logger.info(f"Device came online: {state.name}")
                self._notify_device_change(state, True)

            state.last_seen = datetime.now()

        except Exception as e:
            # Increment failure count
            state._consecutive_failures += 1
            logger.debug(
                f"Health check failed for {state.name} ({state._consecutive_failures}/{FAILURES_BEFORE_OFFLINE}): {e}"
            )

            # Only mark offline after multiple consecutive failures
            if state.online and state._consecutive_failures >= FAILURES_BEFORE_OFFLINE:
                state.online = False
                logger.info(
                    f"Device went offline: {state.name} (after {state._consecutive_failures} failed health checks)"
                )
                self._notify_device_change(state, False)

    async def start(self) -> None:
        """Start the controller."""
        if self._running:
            return

        self._running = True

        # Start service browser
        self._browser = ServiceBrowser(
            service_types=[SERVICE_TYPE_SINK, SERVICE_TYPE_SOURCE, SERVICE_TYPE_FLEET],
            callback=self._on_device_discovered,
        )
        await self._browser.start()

        # Start advertising
        self._advertiser = ControllerAdvertiser(
            name=self.name,
            port=self.control_port,
            device_id=self.device_id,
            display_name=self.display_name,
            description=self.description,
        )
        await self._advertiser.start()

        # Start health check loop
        self._health_check_task = asyncio.create_task(self._health_check_loop())

        logger.info(f"Controller started: {self.display_name}")

    async def stop(self) -> None:
        """Stop the controller."""
        if not self._running:
            return

        self._running = False

        if self._health_check_task:
            self._health_check_task.cancel()
            try:
                await self._health_check_task
            except asyncio.CancelledError:
                pass
            self._health_check_task = None

        if self._advertiser:
            await self._advertiser.stop()
            self._advertiser = None

        if self._browser:
            await self._browser.stop()
            self._browser = None

        logger.info("Controller stopped")

    def get_source(self, identifier: str) -> DeviceState | None:
        """Get a source by ID or name."""
        # Try by key first
        if identifier in self._sources:
            return self._sources[identifier]

        # Try by UUID / display name over a snapshot (a Flask-thread purge may
        # delete entries while the loop thread iterates here).
        for state in list(self._sources.values()):
            if state.id == identifier:
                return state
        for state in list(self._sources.values()):
            if state.name == identifier:
                return state

        return None

    def get_sink(self, identifier: str) -> DeviceState | None:
        """Get a sink by ID or name."""
        # Try by key first
        if identifier in self._sinks:
            return self._sinks[identifier]

        # Try by UUID / display name over a snapshot (see get_source).
        for state in list(self._sinks.values()):
            if state.id == identifier:
                return state
        for state in list(self._sinks.values()):
            if state.name == identifier:
                return state

        return None

    async def set_device_control(self, state: DeviceState, control_id: str, value: Any) -> bool:
        """Set a control value on a device."""
        if not state.online:
            logger.warning(f"Cannot set control on offline device: {state.name}")
            return False

        try:
            req = control_set(0, {control_id: value})

            # Use connection pool if available (for sinks)
            if self._connection_pool and state.device.is_sink:
                resp = await self._connection_pool.request(state.id, req, timeout=5.0)
                if resp is None:
                    logger.warning(f"Failed to set control on {state.name}: no response")
                    return False
            else:
                # Fallback to direct connection (for sources or when no pool)
                client = ControlClient(state.host, state.port)
                await client.connect()
                try:
                    resp = await client.request(req, timeout=5.0)
                finally:
                    await client.close()

            if resp.data.get("status") == "ok":
                state.control_values[control_id] = value
                logger.info(f"Set {control_id}={value} on {state.name}")
                return True
            else:
                logger.warning(f"Failed to set control on {state.name}: {resp.data}")
                return False

        except Exception as e:
            logger.error(f"Error setting control on {state.name}: {e}")
            return False

    async def refresh_device(self, state: DeviceState) -> None:
        """Refresh device info."""
        await self._fetch_device_info(state)
        state.last_seen = datetime.now()

    async def refresh_discovery(self) -> None:
        """Force a refresh of mDNS service discovery.

        Restarts the service browser and refetches capabilities from all
        online devices.
        """
        if self._browser:
            logger.info("Refreshing mDNS discovery...")
            await self._browser.refresh()
            logger.info("mDNS discovery refreshed")

        # Refetch capabilities from all online devices
        all_online = self.online_sources + self.online_sinks
        if all_online:
            await asyncio.gather(
                *(self._fetch_device_info(s) for s in all_online),
                return_exceptions=True,
            )
