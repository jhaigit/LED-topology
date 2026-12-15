"""Routing engine for managing source-to-sink connections."""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any
from uuid import uuid4

import numpy as np

from libltp import (
    ControlClient,
    DataReceiver,
    DataSender,
    DataPacket,
    stream_control,
    stream_setup,
    subscribe,
)
from libltp.addr import dual_stack_bind_address, format_address_port, get_local_ip as _get_local_ip_util
from libltp.types import ColorFormat, Encoding, ScaleMode, StreamAction

from ltp_controller.controller import Controller, DeviceState

# Type hints only - actual import at runtime to avoid circular imports
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ltp_controller.virtual_sources import VirtualSourceManager
    from ltp_controller.sink_connection_pool import SinkConnectionPool
    from ltp_controller.sink_group import SinkGroup

logger = logging.getLogger(__name__)


class RouteMode(str, Enum):
    """Route data flow mode."""

    PROXY = "proxy"  # Controller receives and forwards data
    DIRECT = "direct"  # Source sends directly to sink (controller monitors)


class RouteStatus(str, Enum):
    """Route connection status."""

    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    ERROR = "error"


@dataclass
class RouteTransform:
    """Transformation to apply to routed data."""

    scale_mode: ScaleMode = ScaleMode.FIT
    brightness: float = 1.0
    gamma: float = 1.0
    mirror_x: bool = False
    mirror_y: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "scale_mode": self.scale_mode.value,
            "brightness": self.brightness,
            "gamma": self.gamma,
            "mirror_x": self.mirror_x,
            "mirror_y": self.mirror_y,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RouteTransform":
        return cls(
            scale_mode=ScaleMode(data.get("scale_mode", "fit")),
            brightness=data.get("brightness", 1.0),
            gamma=data.get("gamma", 1.0),
            mirror_x=data.get("mirror_x", False),
            mirror_y=data.get("mirror_y", False),
        )


@dataclass
class Route:
    """A route between a source and a sink."""

    id: str
    name: str
    source_id: str
    sink_id: str
    enabled: bool = True
    mode: RouteMode = RouteMode.PROXY
    transform: RouteTransform = field(default_factory=RouteTransform)
    status: RouteStatus = RouteStatus.DISCONNECTED
    error_message: str | None = None
    created_at: datetime = field(default_factory=datetime.now)

    # Runtime state (not serialized)
    _source_client: ControlClient | None = field(default=None, repr=False)
    _sink_client: ControlClient | None = field(default=None, repr=False)
    _receiver: DataReceiver | None = field(default=None, repr=False)
    _sender: DataSender | None = field(default=None, repr=False)
    _source_stream_id: str | None = field(default=None, repr=False)
    _sink_stream_id: str | None = field(default=None, repr=False)
    _frames_routed: int = field(default=0, repr=False)
    _last_frame_time: datetime | None = field(default=None, repr=False)
    _last_frame: "np.ndarray | None" = field(default=None, repr=False)

    # Format negotiation
    _sink_color_format: ColorFormat = field(default=ColorFormat.RGB, repr=False)

    # Dimension tracking and warnings
    _source_dims: list[int] | None = field(default=None, repr=False)
    _sink_dims: list[int] | None = field(default=None, repr=False)
    _scaling_active: bool = field(default=False, repr=False)
    _no_data_warning: bool = field(default=False, repr=False)
    _connected_at: datetime | None = field(default=None, repr=False)

    # Group route state
    _group_senders: dict[str, DataSender] = field(default_factory=dict, repr=False)
    _group_stream_ids: dict[str, str] = field(default_factory=dict, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "source_id": self.source_id,
            "sink_id": self.sink_id,
            "enabled": self.enabled,
            "mode": self.mode.value,
            "transform": self.transform.to_dict(),
            "status": self.status.value,
            "error_message": self.error_message,
            "created_at": self.created_at.isoformat(),
            "frames_routed": self._frames_routed,
            "source_dims": self._source_dims,
            "sink_dims": self._sink_dims,
            "scaling_active": self._scaling_active,
            "no_data_warning": self._no_data_warning,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Route":
        transform = RouteTransform()
        if "transform" in data:
            transform = RouteTransform.from_dict(data["transform"])

        return cls(
            id=data.get("id", str(uuid4())),
            name=data["name"],
            source_id=data["source_id"],
            sink_id=data["sink_id"],
            enabled=data.get("enabled", True),
            mode=RouteMode(data.get("mode", "proxy")),
            transform=transform,
        )


class RoutingEngine:
    """Manages routes between sources and sinks."""

    def __init__(
        self,
        controller: Controller,
        virtual_source_manager: "VirtualSourceManager | None" = None,
        connection_pool: "SinkConnectionPool | None" = None,
    ):
        self.controller = controller
        self._virtual_source_manager = virtual_source_manager
        self._pool = connection_pool
        self._routes: dict[str, Route] = {}
        self._running = False
        self._route_tasks: dict[str, asyncio.Task] = {}
        self._pending_starts: set[str] = set()
        self._pending_stops: set[str] = set()
        self._pending_restarts: set[str] = set()
        self._monitor_task: asyncio.Task | None = None
        controller.on_device_id_change(self._on_device_id_change)

    def _on_device_id_change(self, old_id: str, new_id: str) -> None:
        """Re-point routes (and running group senders) at a device whose
        stable ID changed. A route's sink_id may also be a group's ID; those
        don't change, and member senders are keyed by member sink ID."""
        for route in self._routes.values():
            if route.source_id == old_id:
                route.source_id = new_id
                logger.info(f"Route {route.name}: source {old_id} -> {new_id}")
            if route.sink_id == old_id:
                route.sink_id = new_id
                logger.info(f"Route {route.name}: sink {old_id} -> {new_id}")
            if old_id in route._group_senders:
                route._group_senders[new_id] = route._group_senders.pop(old_id)
            if old_id in route._group_stream_ids:
                route._group_stream_ids[new_id] = route._group_stream_ids.pop(old_id)

    def set_virtual_source_manager(self, manager: "VirtualSourceManager") -> None:
        """Set the virtual source manager (for late binding)."""
        self._virtual_source_manager = manager

    def set_connection_pool(self, pool: "SinkConnectionPool") -> None:
        """Set the connection pool (for late binding)."""
        self._pool = pool

    def _is_virtual_source(self, source_id: str) -> bool:
        """Check if a source ID refers to a virtual source."""
        if not self._virtual_source_manager:
            return False
        return self._virtual_source_manager.get(source_id) is not None

    @property
    def routes(self) -> list[Route]:
        """Get all routes."""
        return list(self._routes.values())

    @property
    def active_routes(self) -> list[Route]:
        """Get enabled and connected routes."""
        return [
            r
            for r in self._routes.values()
            if r.enabled and r.status == RouteStatus.CONNECTED
        ]

    def route_exists(self, source_id: str, sink_id: str) -> bool:
        """Check if a route already exists for this source/sink pair."""
        for route in self._routes.values():
            if route.source_id == source_id and route.sink_id == sink_id:
                return True
        return False

    def create_route(
        self,
        name: str,
        source_id: str,
        sink_id: str,
        mode: RouteMode = RouteMode.PROXY,
        transform: RouteTransform | None = None,
        enabled: bool = True,
    ) -> Route | None:
        """Create a new route. Returns None if route already exists."""
        # Check for duplicate
        if self.route_exists(source_id, sink_id):
            logger.warning(f"Route already exists: {source_id} -> {sink_id}")
            return None

        route_id = str(uuid4())[:8]

        route = Route(
            id=route_id,
            name=name,
            source_id=source_id,
            sink_id=sink_id,
            mode=mode,
            transform=transform or RouteTransform(),
            enabled=enabled,
        )

        self._routes[route_id] = route
        logger.info(f"Created route: {name} ({source_id} -> {sink_id})")

        # Mark for starting (will be picked up by _check_pending_routes)
        if self._running and enabled:
            self._pending_starts.add(route_id)

        return route

    def get_route(self, route_id: str) -> Route | None:
        """Get a route by ID."""
        return self._routes.get(route_id)

    def update_route(
        self,
        route_id: str,
        name: str | None = None,
        enabled: bool | None = None,
        transform: RouteTransform | None = None,
        mode: RouteMode | None = None,
    ) -> Route | None:
        """Update a route's configuration."""
        route = self._routes.get(route_id)
        if not route:
            return None

        # Track whether the running route needs a restart
        needs_restart = False

        if name is not None:
            route.name = name
        if transform is not None:
            route.transform = transform
        if mode is not None and mode != route.mode:
            route.mode = mode
            needs_restart = True

        if enabled is not None and enabled != route.enabled:
            route.enabled = enabled
            if self._running:
                if enabled:
                    self._pending_starts.add(route_id)
                else:
                    self._pending_stops.add(route_id)
        elif needs_restart and route.enabled and self._running:
            # Mode changed on a running route - must stop then restart
            self._pending_restarts.add(route_id)

        return route

    async def delete_route(self, route_id: str) -> bool:
        """Delete a route."""
        route = self._routes.pop(route_id, None)
        if not route:
            return False

        await self._stop_route(route)
        logger.info(f"Deleted route: {route.name}")
        return True

    async def enable_route(self, route_id: str) -> bool:
        """Enable a route."""
        route = self._routes.get(route_id)
        if not route:
            return False

        if not route.enabled:
            route.enabled = True
            if self._running:
                self._pending_starts.add(route_id)
        return True

    async def disable_route(self, route_id: str) -> bool:
        """Disable a route."""
        route = self._routes.get(route_id)
        if not route:
            return False

        if route.enabled:
            route.enabled = False
            if self._running:
                self._pending_stops.add(route_id)
        return True

    async def _run_route(self, route: Route) -> None:
        """Run a route's data flow with automatic reconnection."""
        reconnect_delay = 2.0
        max_reconnect_delay = 30.0

        while route.enabled and self._running:
            route.status = RouteStatus.CONNECTING
            route.error_message = None

            try:
                # Check if source is a virtual source
                if self._is_virtual_source(route.source_id):
                    virtual_source = self._virtual_source_manager.get(route.source_id)
                    if not virtual_source:
                        raise ValueError(f"Virtual source not found: {route.source_id}")

                    # Check if target is a sink group
                    group = self.controller.get_sink_group(route.sink_id)
                    if group:
                        group.recompute(self.controller)
                        any_online = any(
                            (s := self.controller.get_sink(m.sink_id)) and s.online
                            for m in group.members
                        )
                        if not any_online:
                            route.status = RouteStatus.DISCONNECTED
                            route.error_message = "Waiting for group members"
                            logger.info(f"Route {route.name}: {route.error_message}")
                            await asyncio.sleep(reconnect_delay)
                            continue
                        await self._run_group_route(route, virtual_source, group)
                        break

                    sink = self.controller.get_sink(route.sink_id)
                    if not sink:
                        raise ValueError(f"Sink not found: {route.sink_id}")

                    # Wait for sink to be online
                    if not sink.online:
                        route.status = RouteStatus.DISCONNECTED
                        route.error_message = f"Waiting for: {sink.name}"
                        logger.info(f"Route {route.name}: {route.error_message}")
                        await asyncio.sleep(reconnect_delay)
                        continue

                    await self._run_virtual_source_route(route, virtual_source, sink)
                    break

                # Get source and sink devices
                source = self.controller.get_source(route.source_id)

                if not source:
                    raise ValueError(f"Source not found: {route.source_id}")

                # Check if target is a sink group
                group = self.controller.get_sink_group(route.sink_id)
                if group:
                    if not source.online:
                        route.status = RouteStatus.DISCONNECTED
                        route.error_message = f"Waiting for: {source.name}"
                        logger.info(f"Route {route.name}: {route.error_message}")
                        await asyncio.sleep(reconnect_delay)
                        continue
                    group.recompute(self.controller)
                    any_online = any(
                        (s := self.controller.get_sink(m.sink_id)) and s.online
                        for m in group.members
                    )
                    if not any_online:
                        route.status = RouteStatus.DISCONNECTED
                        route.error_message = "Waiting for group members"
                        logger.info(f"Route {route.name}: {route.error_message}")
                        await asyncio.sleep(reconnect_delay)
                        continue
                    await self._run_proxy_group_route(route, source, group)
                    break

                sink = self.controller.get_sink(route.sink_id)
                if not sink:
                    raise ValueError(f"Sink not found: {route.sink_id}")

                # Wait for devices to be online
                if not source.online or not sink.online:
                    route.status = RouteStatus.DISCONNECTED
                    offline = []
                    if not source.online:
                        offline.append(source.name)
                    if not sink.online:
                        offline.append(sink.name)
                    route.error_message = f"Waiting for: {', '.join(offline)}"
                    logger.info(f"Route {route.name}: {route.error_message}")
                    await asyncio.sleep(reconnect_delay)
                    continue

                if route.mode == RouteMode.PROXY:
                    await self._run_proxy_route(route, source, sink)
                else:
                    await self._run_direct_route(route, source, sink)

                # If we get here normally (route disabled), exit loop
                break

            except asyncio.CancelledError:
                logger.info(f"Route {route.name} cancelled")
                route.status = RouteStatus.DISCONNECTED
                break
            except asyncio.TimeoutError:
                logger.warning(f"Route {route.name}: Connection timeout, will retry")
                route.status = RouteStatus.DISCONNECTED
                route.error_message = "Connection timeout, retrying..."
            except Exception as e:
                import traceback
                logger.warning(f"Route {route.name} error: {type(e).__name__}: {e}")
                logger.debug(traceback.format_exc())
                route.status = RouteStatus.DISCONNECTED
                route.error_message = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
            finally:
                await self._cleanup_route(route)

            # Wait before reconnecting (with backoff)
            if route.enabled and self._running:
                logger.info(f"Route {route.name}: Reconnecting in {reconnect_delay:.1f}s...")
                await asyncio.sleep(reconnect_delay)
                reconnect_delay = min(reconnect_delay * 1.5, max_reconnect_delay)

        route.status = RouteStatus.DISCONNECTED

    def _check_source_connection(self, route: Route) -> None:
        """Give the route up if the connection its subscription was made on is gone.

        A source keeps a subscription for as long as that control connection
        lasts. A source that restarts - a microcontroller after a watchdog
        reset, say - comes back within seconds with the subscription
        forgotten and is never seen offline by discovery, so the connection is
        the one thing that tells. Raising here ends the route's run;
        _run_route then connects and subscribes again.
        """
        client = route._source_client
        if client is not None and not client.is_connected:
            logger.warning(f"Route {route.name}: Source's control connection was lost")
            raise ConnectionError("Source's control connection was lost")

    async def _run_proxy_route(
        self, route: Route, source: DeviceState, sink: DeviceState
    ) -> None:
        """Run a proxy route where controller forwards data."""
        logger.info(f"Starting proxy route: {route.name}")

        # Set up stream to sink via pool
        sink_dims = self._get_dimensions(sink)
        route._sink_color_format = self._get_preferred_format(sink)
        setup_req = stream_setup(0, route._sink_color_format, Encoding.RAW)

        if self._pool:
            setup_resp = await self._pool.request(sink.id, setup_req)
            if not setup_resp:
                raise ValueError("Sink stream setup failed: no response from pool")
        else:
            # Fallback to direct connection if no pool
            route._sink_client = ControlClient(sink.host, sink.port)
            await route._sink_client.connect()
            setup_resp = await route._sink_client.request(setup_req)

        if setup_resp.data.get("status") != "ok":
            raise ValueError(f"Sink stream setup failed: {setup_resp.data}")

        sink_udp_port = setup_resp.data["udp_port"]
        route._sink_stream_id = setup_resp.data["stream_id"]

        # Start data sender to sink
        route._sender = DataSender(self._data_host(sink), sink_udp_port)
        await route._sender.start()

        # Start stream on sink
        start_req = stream_control(0, route._sink_stream_id, StreamAction.START)
        if self._pool:
            await self._pool.request(sink.id, start_req)
        else:
            await route._sink_client.request(start_req)

        # Start data receiver FIRST to get the port for callback
        source_dims = self._get_dimensions(source)
        route._receiver = DataReceiver(dual_stack_bind_address(), 0)

        def on_data(packet: DataPacket) -> None:
            self._handle_packet(route, packet, source_dims, sink_dims)

        route._receiver.handler = on_data
        await route._receiver.start()

        receiver_port = route._receiver.actual_port

        # Get our local IP address (the one the source can reach us on)
        local_ip = self._get_local_ip(source.host)

        # Connect to source
        route._source_client = ControlClient(source.host, source.port, keepalive=True)
        await route._source_client.connect()

        # Subscribe to source with callback address
        logger.info(f"Subscribing to source with callback {format_address_port(local_ip, receiver_port)}")
        sub_req = subscribe(
            0, source_dims, "rgb", 30,
            callback_host=local_ip,
            callback_port=receiver_port,
        )
        sub_resp = await route._source_client.request(sub_req)

        if sub_resp.data.get("status") != "ok":
            raise ValueError(f"Source subscribe failed: {sub_resp.data}")

        route._source_stream_id = sub_resp.data["stream_id"]

        # Store dimension info and detect scaling
        route._source_dims = source_dims
        route._sink_dims = sink_dims
        route._scaling_active = source_dims != sink_dims
        route._connected_at = datetime.now()
        route._no_data_warning = False

        if route._scaling_active:
            logger.info(
                f"Route {route.name}: Scaling active "
                f"({source_dims} -> {sink_dims}, mode={route.transform.scale_mode.value})"
            )

        route.status = RouteStatus.CONNECTED
        logger.info(
            f"Route {route.name} connected: "
            f"{source.name} -> controller:{receiver_port} -> {sink.name}:{sink_udp_port}"
        )

        # Keep running until cancelled or device goes offline
        no_data_check_time = datetime.now()
        initial_frames = route._frames_routed

        while route.enabled:
            await asyncio.sleep(1.0)

            # Check if devices are still online
            current_sink = self.controller.get_sink(route.sink_id)
            current_source = self.controller.get_source(route.source_id)

            if not current_sink or not current_sink.online:
                logger.warning(f"Route {route.name}: Sink went offline")
                raise ConnectionError("Sink went offline")

            if not current_source or not current_source.online:
                logger.warning(f"Route {route.name}: Source went offline")
                raise ConnectionError("Source went offline")

            self._check_source_connection(route)

            # Check for no-data warning (no frames in 5 seconds after connection)
            elapsed = (datetime.now() - no_data_check_time).total_seconds()
            if elapsed >= 5.0 and route._frames_routed == initial_frames:
                if not route._no_data_warning:
                    route._no_data_warning = True
                    route.error_message = "No data received - check source output"
                    logger.warning(f"Route {route.name}: {route.error_message}")
            elif route._frames_routed > initial_frames:
                # Data flowing, clear warning
                if route._no_data_warning:
                    route._no_data_warning = False
                    route.error_message = None
                no_data_check_time = datetime.now()
                initial_frames = route._frames_routed

    async def _run_direct_route(
        self, route: Route, source: DeviceState, sink: DeviceState
    ) -> None:
        """Run a direct route where source sends directly to sink."""
        logger.info(f"Starting direct route: {route.name}")

        # Set up stream to sink via pool
        # Note: direct routes send source data straight to sink, so format
        # negotiation is limited — source may not convert. Use RGB for safety.
        route._sink_color_format = ColorFormat.RGB
        setup_req = stream_setup(0, route._sink_color_format, Encoding.RAW)

        if self._pool:
            setup_resp = await self._pool.request(sink.id, setup_req)
            if not setup_resp:
                raise ValueError("Sink stream setup failed: no response from pool")
        else:
            # Fallback to direct connection if no pool
            route._sink_client = ControlClient(sink.host, sink.port)
            await route._sink_client.connect()
            setup_resp = await route._sink_client.request(setup_req)

        if setup_resp.data.get("status") != "ok":
            raise ValueError(f"Sink stream setup failed: {setup_resp.data}")

        sink_udp_port = setup_resp.data["udp_port"]
        route._sink_stream_id = setup_resp.data["stream_id"]

        # Start stream on sink
        start_req = stream_control(0, route._sink_stream_id, StreamAction.START)
        if self._pool:
            await self._pool.request(sink.id, start_req)
        else:
            await route._sink_client.request(start_req)

        # Connect to source and tell it to stream to sink
        route._source_client = ControlClient(source.host, source.port, keepalive=True)
        await route._source_client.connect()

        # Subscribe with sink's address as callback target
        source_dims = self._get_dimensions(source)
        sink_dims = self._get_dimensions(sink)
        logger.info(f"Direct route: telling source to send to {sink.host}:{sink_udp_port}")
        sub_req = subscribe(
            0, sink_dims, "rgb", 30,
            callback_host=sink.host,
            callback_port=sink_udp_port,
        )
        sub_resp = await route._source_client.request(sub_req)

        if sub_resp.data.get("status") != "ok":
            raise ValueError(f"Source subscribe failed: {sub_resp.data}")

        route._source_stream_id = sub_resp.data["stream_id"]

        # Store dimension info and detect scaling
        route._source_dims = source_dims
        route._sink_dims = sink_dims
        route._scaling_active = source_dims != sink_dims
        route._connected_at = datetime.now()
        route._no_data_warning = False

        if route._scaling_active:
            logger.warning(
                f"Route {route.name}: Dimension mismatch in direct mode "
                f"({source_dims} -> {sink_dims}) - scaling not applied in direct mode"
            )

        route.status = RouteStatus.CONNECTED
        logger.info(
            f"Direct route {route.name} connected: "
            f"{source.name} -> {sink.name}:{sink_udp_port}"
        )

        # Keep running until cancelled or device goes offline
        while route.enabled:
            await asyncio.sleep(1.0)

            # Check if devices are still online
            current_sink = self.controller.get_sink(route.sink_id)
            current_source = self.controller.get_source(route.source_id)

            if not current_sink or not current_sink.online:
                logger.warning(f"Route {route.name}: Sink went offline")
                raise ConnectionError("Sink went offline")

            if not current_source or not current_source.online:
                logger.warning(f"Route {route.name}: Source went offline")
                raise ConnectionError("Source went offline")

            self._check_source_connection(route)

    async def _run_virtual_source_route(
        self, route: Route, virtual_source: "VirtualSource", sink: DeviceState
    ) -> None:
        """Run a route from a virtual source to a sink."""
        from ltp_controller.virtual_sources.base import VirtualSource

        logger.info(f"Starting virtual source route: {route.name}")
        logger.info(f"Virtual source config: output_dimensions={virtual_source.config.output_dimensions}")
        logger.info(f"Sink properties: {sink.device.properties}")

        # Get sink dimensions
        sink_dims = self._get_dimensions(sink)
        num_pixels = np.prod(sink_dims)

        # Negotiate color format
        route._sink_color_format = self._get_preferred_format(sink)

        # Set up stream to sink via pool
        setup_req = stream_setup(0, route._sink_color_format, Encoding.RAW)

        if self._pool:
            setup_resp = await self._pool.request(sink.id, setup_req)
            if not setup_resp:
                raise ValueError("Sink stream setup failed: no response from pool")
        else:
            # Fallback to direct connection if no pool
            route._sink_client = ControlClient(sink.host, sink.port)
            await route._sink_client.connect()
            setup_resp = await route._sink_client.request(setup_req)

        if setup_resp.data.get("status") != "ok":
            raise ValueError(f"Sink stream setup failed: {setup_resp.data}")

        sink_udp_port = setup_resp.data["udp_port"]
        route._sink_stream_id = setup_resp.data["stream_id"]

        # Start data sender to sink
        route._sender = DataSender(self._data_host(sink), sink_udp_port)
        await route._sender.start()

        # Start stream on sink
        start_req = stream_control(0, route._sink_stream_id, StreamAction.START)
        if self._pool:
            await self._pool.request(sink.id, start_req)
        else:
            await route._sink_client.request(start_req)

        # Store dimension info
        source_dims = virtual_source.config.output_dimensions
        route._source_dims = source_dims
        route._sink_dims = sink_dims
        route._scaling_active = source_dims != sink_dims
        route._connected_at = datetime.now()
        route._no_data_warning = False

        if route._scaling_active:
            logger.info(
                f"Route {route.name}: Scaling active "
                f"({source_dims} -> {sink_dims}, mode={route.transform.scale_mode.value})"
            )

        # Start the virtual source if not already running
        if not virtual_source.is_running:
            virtual_source.start()

        route.status = RouteStatus.CONNECTED
        logger.info(
            f"Virtual source route {route.name} connected: "
            f"{virtual_source.name} -> {sink.name}:{sink_udp_port}"
        )

        # Get frame interval from virtual source config (clamp rate so a
        # sub-1 fps or zero rate can't divide-by-zero or produce int(fps)==0)
        frame_interval = 1.0 / max(0.1, virtual_source.config.frame_rate)

        # Calculate render size - use source dimensions, scale to sink later
        source_pixel_count = np.prod(source_dims)

        # Render loop
        while route.enabled and self._running:
            try:
                # Render frame from virtual source at its configured size
                pixels = virtual_source.render_frame(source_pixel_count)

                # Apply transforms
                if route._scaling_active:
                    pixels = self._scale_pixels(
                        pixels, source_dims, sink_dims, route.transform
                    )

                # Apply brightness from route transform
                if route.transform.brightness != 1.0:
                    pixels = (pixels * route.transform.brightness).astype(np.uint8)

                # Apply gamma
                if route.transform.gamma != 1.0:
                    normalized = pixels / 255.0
                    corrected = np.power(normalized, route.transform.gamma)
                    pixels = (corrected * 255).astype(np.uint8)

                # Store for preview
                route._last_frame = pixels

                # Send to sink using negotiated format
                if route._sender:
                    route._sender.send(pixels, route._sink_color_format, Encoding.RAW)
                    route._frames_routed += 1
                    route._last_frame_time = datetime.now()

            except Exception as e:
                logger.warning(f"Error rendering virtual source for route {route.name}: {e}")

            # Check if sink is still online (every second or so)
            if route._frames_routed % max(1, int(1.0 / frame_interval)) == 0:
                current_sink = self.controller.get_sink(route.sink_id)
                if not current_sink or not current_sink.online:
                    logger.warning(f"Route {route.name}: Sink went offline")
                    raise ConnectionError("Sink went offline")

            await asyncio.sleep(frame_interval)

    async def _run_group_route(
        self, route: Route, virtual_source: "VirtualSource", group: "SinkGroup"
    ) -> None:
        """Run a route from a virtual source to a sink group."""
        from ltp_controller.virtual_sources.base import VirtualSource

        logger.info(
            f"Starting group route: {route.name} -> {group.name} "
            f"({group.total_pixels} pixels, {len(group.members)} members)"
        )

        route._sink_color_format = ColorFormat.RGB

        for member in group.members:
            sink = self.controller.get_sink(member.sink_id)
            if not sink or not sink.online:
                logger.warning(f"Group member {member.sink_id} not available, skipping")
                continue

            try:
                setup_req = stream_setup(0, ColorFormat.RGB, Encoding.RAW)
                if self._pool:
                    setup_resp = await self._pool.request(sink.id, setup_req)
                    if not setup_resp or setup_resp.data.get("status") != "ok":
                        logger.warning(f"Stream setup failed for group member {sink.name}")
                        continue
                else:
                    continue

                udp_port = setup_resp.data["udp_port"]
                stream_id = setup_resp.data["stream_id"]

                sender = DataSender(self._data_host(sink), udp_port)
                await sender.start()

                start_req = stream_control(0, stream_id, StreamAction.START)
                await self._pool.request(sink.id, start_req)

                route._group_senders[member.sink_id] = sender
                route._group_stream_ids[member.sink_id] = stream_id
                logger.info(f"Group member {sink.name}: stream to :{udp_port}")
            except Exception as e:
                logger.warning(f"Failed to set up group member {sink.name}: {e}")

        if not route._group_senders:
            raise ValueError("No group members available")

        source_dims = virtual_source.config.output_dimensions
        route._source_dims = source_dims
        route._sink_dims = [group.total_pixels]
        route._scaling_active = False
        route._connected_at = datetime.now()
        route._no_data_warning = False

        if not virtual_source.is_running:
            virtual_source.start()

        route.status = RouteStatus.CONNECTED
        logger.info(
            f"Group route {route.name} connected: "
            f"{virtual_source.name} -> {group.name} "
            f"({len(route._group_senders)}/{len(group.members)} members)"
        )

        frame_interval = 1.0 / max(0.1, virtual_source.config.frame_rate)

        while route.enabled and self._running:
            try:
                pixels = virtual_source.render_frame(group.total_pixels)

                if route.transform.brightness != 1.0:
                    pixels = (pixels * route.transform.brightness).astype(np.uint8)

                if route.transform.gamma != 1.0:
                    normalized = pixels / 255.0
                    corrected = np.power(normalized, route.transform.gamma)
                    pixels = (corrected * 255).astype(np.uint8)

                route._last_frame = pixels

                for member in group.members:
                    sender = route._group_senders.get(member.sink_id)
                    if not sender:
                        continue
                    start_idx = member.pixel_offset
                    end_idx = start_idx + member.pixel_count
                    segment = pixels[start_idx:end_idx]
                    if member.reversed:
                        segment = segment[::-1].copy()
                    sender.send(segment, ColorFormat.RGB, Encoding.RAW)

                route._frames_routed += 1
                route._last_frame_time = datetime.now()

            except Exception as e:
                logger.warning(f"Error rendering group route {route.name}: {e}")

            if route._frames_routed % max(1, int(1.0 / frame_interval)) == 0:
                any_online = any(
                    (s := self.controller.get_sink(m.sink_id)) and s.online
                    for m in group.members
                )
                if not any_online:
                    raise ConnectionError("All group members went offline")

            await asyncio.sleep(frame_interval)

    async def _run_proxy_group_route(
        self, route: Route, source: DeviceState, group: "SinkGroup"
    ) -> None:
        """Run a proxy route from a physical source to a sink group."""
        logger.info(
            f"Starting proxy group route: {route.name} -> {group.name} "
            f"({group.total_pixels} pixels, {len(group.members)} members)"
        )

        route._sink_color_format = ColorFormat.RGB

        # Set up streams to each online member
        for member in group.members:
            sink = self.controller.get_sink(member.sink_id)
            if not sink or not sink.online:
                logger.warning(f"Group member {member.sink_id} not available, skipping")
                continue
            try:
                setup_req = stream_setup(0, ColorFormat.RGB, Encoding.RAW)
                if self._pool:
                    setup_resp = await self._pool.request(sink.id, setup_req)
                    if not setup_resp or setup_resp.data.get("status") != "ok":
                        logger.warning(f"Stream setup failed for group member {sink.name}")
                        continue
                else:
                    continue

                udp_port = setup_resp.data["udp_port"]
                stream_id = setup_resp.data["stream_id"]

                sender = DataSender(self._data_host(sink), udp_port)
                await sender.start()

                start_req = stream_control(0, stream_id, StreamAction.START)
                await self._pool.request(sink.id, start_req)

                route._group_senders[member.sink_id] = sender
                route._group_stream_ids[member.sink_id] = stream_id
                logger.info(f"Group member {sink.name}: stream to :{udp_port}")
            except Exception as e:
                logger.warning(f"Failed to set up group member {sink.name}: {e}")

        if not route._group_senders:
            raise ValueError("No group members available")

        # Subscribe to source — request at group total pixels
        source_dims = self._get_dimensions(source)
        route._receiver = DataReceiver(dual_stack_bind_address(), 0)

        def on_data(packet: DataPacket) -> None:
            self._handle_group_packet(route, packet, source_dims, group)

        route._receiver.handler = on_data
        await route._receiver.start()

        receiver_port = route._receiver.actual_port
        local_ip = self._get_local_ip(source.host)

        route._source_client = ControlClient(source.host, source.port, keepalive=True)
        await route._source_client.connect()

        logger.info(f"Subscribing to source with callback {format_address_port(local_ip, receiver_port)}")
        sub_req = subscribe(
            0, source_dims, "rgb", 30,
            callback_host=local_ip,
            callback_port=receiver_port,
        )
        sub_resp = await route._source_client.request(sub_req)

        if sub_resp.data.get("status") != "ok":
            raise ValueError(f"Source subscribe failed: {sub_resp.data}")

        route._source_stream_id = sub_resp.data["stream_id"]

        route._source_dims = source_dims
        route._sink_dims = [group.total_pixels]
        source_pixel_count = int(np.prod(source_dims))
        route._scaling_active = source_pixel_count != group.total_pixels
        if route._scaling_active:
            logger.info(
                f"Route {route.name}: Scaling active "
                f"({source_dims} -> [{group.total_pixels}])"
            )
        route._connected_at = datetime.now()
        route._no_data_warning = False

        route.status = RouteStatus.CONNECTED
        logger.info(
            f"Proxy group route {route.name} connected: "
            f"{source.name} -> {group.name} "
            f"({len(route._group_senders)}/{len(group.members)} members)"
        )

        no_data_check_time = datetime.now()
        initial_frames = route._frames_routed

        while route.enabled:
            await asyncio.sleep(1.0)

            current_source = self.controller.get_source(route.source_id)
            if not current_source or not current_source.online:
                raise ConnectionError("Source went offline")

            self._check_source_connection(route)

            any_online = any(
                (s := self.controller.get_sink(m.sink_id)) and s.online
                for m in group.members
            )
            if not any_online:
                raise ConnectionError("All group members went offline")

            elapsed = (datetime.now() - no_data_check_time).total_seconds()
            if elapsed >= 5.0 and route._frames_routed == initial_frames:
                if not route._no_data_warning:
                    route._no_data_warning = True
                    route.error_message = "No data received - check source output"
                    logger.warning(f"Route {route.name}: {route.error_message}")
            elif route._frames_routed > initial_frames:
                if route._no_data_warning:
                    route._no_data_warning = False
                    route.error_message = None
                no_data_check_time = datetime.now()
                initial_frames = route._frames_routed

    def _handle_group_packet(
        self, route: Route, packet: DataPacket,
        source_dims: list[int], group: "SinkGroup"
    ) -> None:
        """Handle an incoming packet and fan out to group member sinks."""
        try:
            pixels = packet.pixel_data

            # Scale source data to group total pixels if sizes differ
            source_count = int(np.prod(source_dims))
            if source_count != group.total_pixels:
                pixels = self._scale_pixels(
                    pixels, source_dims, [group.total_pixels], route.transform
                )

            if route.transform.brightness != 1.0:
                pixels = (pixels * route.transform.brightness).astype(np.uint8)

            if route.transform.gamma != 1.0:
                normalized = pixels / 255.0
                corrected = np.power(normalized, route.transform.gamma)
                pixels = (corrected * 255).astype(np.uint8)

            route._last_frame = pixels

            for member in group.members:
                sender = route._group_senders.get(member.sink_id)
                if not sender:
                    continue
                start_idx = member.pixel_offset
                end_idx = start_idx + member.pixel_count
                segment = pixels[start_idx:end_idx]
                if member.reversed:
                    segment = segment[::-1].copy()
                sender.send(segment, ColorFormat.RGB, Encoding.RAW)

            route._frames_routed += 1
            route._last_frame_time = datetime.now()

        except Exception as e:
            logger.warning(f"Error forwarding group packet for route {route.name}: {e}")

    def _handle_packet(
        self,
        route: Route,
        packet: DataPacket,
        source_dims: list[int],
        sink_dims: list[int],
    ) -> None:
        """Handle an incoming packet and forward to sink."""
        try:
            # Apply transforms
            pixels = packet.pixel_data

            # Scale if dimensions differ
            if source_dims != sink_dims:
                orig_shape = pixels.shape
                pixels = self._scale_pixels(pixels, source_dims, sink_dims, route.transform)
                if route._frames_routed == 0:
                    logger.info(
                        f"Route {route.name}: Scaling {orig_shape} -> {pixels.shape} "
                        f"(dims: {source_dims} -> {sink_dims}, mode: {route.transform.scale_mode})"
                    )

            # Apply brightness
            if route.transform.brightness != 1.0:
                pixels = (pixels * route.transform.brightness).astype(np.uint8)

            # Apply gamma
            if route.transform.gamma != 1.0:
                normalized = pixels / 255.0
                corrected = np.power(normalized, route.transform.gamma)
                pixels = (corrected * 255).astype(np.uint8)

            # Store the ndarray for preview; the web handler converts to a list
            # on demand. Doing .tolist() here ran on every routed frame on the
            # event-loop thread whether or not anyone was previewing.
            route._last_frame = pixels

            # Send to sink using negotiated format
            if route._sender:
                route._sender.send(pixels, route._sink_color_format, packet.encoding)
                route._frames_routed += 1
                route._last_frame_time = datetime.now()

        except Exception as e:
            logger.warning(f"Error forwarding packet for route {route.name}: {e}")

    def _scale_pixels(
        self,
        pixels: np.ndarray,
        source_dims: list[int],
        sink_dims: list[int],
        transform: RouteTransform,
    ) -> np.ndarray:
        """Scale pixel data from source to sink dimensions."""
        from libltp import scale_buffer

        source_count = np.prod(source_dims)
        sink_count = np.prod(sink_dims)

        logger.debug(f"_scale_pixels: input shape={pixels.shape}, source_dims={source_dims}, "
                    f"sink_dims={sink_dims}, mode={transform.scale_mode}")

        if source_count == sink_count:
            logger.debug("_scale_pixels: no scaling needed (same count)")
            return pixels

        # Simple linear scaling for now
        if len(source_dims) == 1 and len(sink_dims) == 1:
            # Linear to linear - pass as tuple
            logger.debug(f"_scale_pixels: linear {source_dims[0]} -> {sink_dims[0]}, "
                        f"input shape={pixels.shape}, mode={transform.scale_mode.value}")
            result = scale_buffer(pixels, (sink_dims[0],), transform.scale_mode)
            logger.debug(f"_scale_pixels: output shape={result.shape}, "
                        f"non-zero pixels={np.count_nonzero(result.sum(axis=1))}/{len(result)}")
            return result

        # For matrices, reshape and scale
        # This is a simplified version
        if pixels.shape[0] == source_count:
            # Already flat, just resize
            from scipy.ndimage import zoom

            factor = sink_count / source_count
            if pixels.ndim == 2:
                result = zoom(pixels, (factor, 1), order=1)
            else:
                result = zoom(pixels, factor, order=1)
            logger.debug(f"_scale_pixels: matrix scaling factor={factor}, output shape={result.shape}")
            return result[:sink_count].astype(np.uint8)

        logger.warning(f"_scale_pixels: no scaling applied, returning input unchanged")
        return pixels

    def _get_local_ip(self, remote_host: str) -> str:
        """Get local IP address that can reach the remote host."""
        return _get_local_ip_util(remote_host)

    def _get_preferred_format(self, sink: DeviceState) -> ColorFormat:
        """Determine the preferred color format for a sink."""
        caps = sink.capabilities
        if not caps:
            return ColorFormat.RGB

        preferred = caps.get("preferred_format")
        if preferred == "mono_packed":
            return ColorFormat.MONO_PACKED
        if preferred == "grayscale":
            return ColorFormat.GRAYSCALE

        return ColorFormat.RGB

    def _get_dimensions(self, device: DeviceState) -> list[int]:
        """Get pixel dimensions from device."""
        props = device.device.properties

        # Try dim property (e.g., "60" or "16x16")
        if props.get("dim"):
            dim_str = props["dim"]
            return [int(d) for d in dim_str.split("x")]

        # Try pixels property
        if props.get("pixels"):
            return [int(props["pixels"])]

        # Try output property (for sources)
        if props.get("output"):
            output_str = props["output"]
            return [int(d) for d in output_str.split("x")]

        # Default
        return [60]

    async def _stop_route(self, route: Route) -> None:
        """Stop a route."""
        # Cancel the task if running
        task = self._route_tasks.pop(route.id, None)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                # A route task that died with a stored exception would otherwise
                # re-raise here and kill the caller (the monitor loop).
                logger.warning(f"Route task for {route.name} ended with error: {e}")

        await self._cleanup_route(route)

    def _sink_has_other_active_routes(self, route: Route) -> bool:
        """Check if another active route uses the same sink."""
        # Snapshot: _routes may be mutated by create/delete on a Flask thread.
        for other in list(self._routes.values()):
            if other.id != route.id and other.sink_id == route.sink_id and other.status == RouteStatus.CONNECTED:
                return True
        return False

    def _data_host(self, sink: DeviceState) -> str:
        """The address to send the sink's pixel data to."""
        return self._pool.data_host(sink) if self._pool else sink.host

    def _sink_stops_single_streams(self, sink_id: str) -> bool:
        """Whether a STOP ends only the stream it names on this sink. Others
        go dark on any STOP (see STREAM_STOP_SINGLE in ltp_serial_sink)."""
        sink = self.controller.get_sink(sink_id)
        return bool(sink and (sink.capabilities or {}).get("stream_stop") == "single")

    async def _cleanup_route(self, route: Route) -> None:
        """Clean up route resources."""
        logger.info(f"Cleaning up route {route.name}: sink_client={route._sink_client is not None}, "
                   f"sink_stream_id={route._sink_stream_id}, using_pool={self._pool is not None}")

        # Stop receiver
        if route._receiver:
            await route._receiver.stop()
            route._receiver = None

        # Stop sender
        if route._sender:
            await route._sender.stop()
            route._sender = None

        # Stop group senders and streams (sink group routes)
        for sender in route._group_senders.values():
            await sender.stop()
        for sink_id, stream_id in list(route._group_stream_ids.items()):
            try:
                stop_req = stream_control(0, stream_id, StreamAction.STOP)
                if self._pool:
                    await self._pool.request(sink_id, stop_req, timeout=2.0)
            except Exception as e:
                logger.warning(f"Failed to stop group stream for {sink_id}: {e}")
        route._group_senders.clear()
        route._group_stream_ids.clear()

        # Stop stream on sink — skip if another active route uses the same sink
        # and the STOP would interrupt that route too
        skip_sink_stop = self._sink_has_other_active_routes(
            route
        ) and not self._sink_stops_single_streams(route.sink_id)
        if skip_sink_stop:
            logger.info(f"Skipping sink STOP for route {route.name}: another route shares the sink")

        if route._sink_stream_id and not skip_sink_stop:
            try:
                logger.info(f"Sending STOP command for stream {route._sink_stream_id} to sink")
                stop_req = stream_control(0, route._sink_stream_id, StreamAction.STOP)

                if self._pool and not route._sink_client:
                    # Get sink_id from the route
                    resp = await self._pool.request(route.sink_id, stop_req, timeout=2.0)
                    logger.info(f"STOP response from sink (via pool): {resp.data if resp else 'None'}")
                elif route._sink_client:
                    resp = await route._sink_client.request(stop_req, timeout=2.0)
                    logger.info(f"STOP response from sink: {resp.data if resp else 'None'}")
                else:
                    logger.info(f"Skipping STOP for route {route.name}: no pool or sink_client")
            except Exception as e:
                logger.warning(f"Failed to send STOP to sink for route {route.name}: {e}")
        else:
            logger.info(f"Skipping STOP for route {route.name}: no sink_stream_id")

        # Stop stream on source
        if route._source_client and route._source_stream_id:
            try:
                logger.info(f"Sending STOP command for stream {route._source_stream_id} to source")
                stop_req = stream_control(0, route._source_stream_id, StreamAction.STOP)
                resp = await route._source_client.request(stop_req, timeout=2.0)
                logger.info(f"STOP response from source: {resp.data if resp else 'None'}")
            except Exception as e:
                logger.warning(f"Failed to send STOP to source for route {route.name}: {e}")

        if route._source_client:
            try:
                await route._source_client.close()
            except Exception:
                pass
            route._source_client = None

        if route._sink_client:
            try:
                await route._sink_client.close()
            except Exception:
                pass
            route._sink_client = None

        route._source_stream_id = None
        route._sink_stream_id = None
        route.status = RouteStatus.DISCONNECTED

        logger.info(f"Route {route.name} cleaned up")

    def _spawn_route_task(self, route: Route) -> asyncio.Task:
        """Create and register a route task with self-cleaning done handling.

        The done callback removes the finished task from _route_tasks (so a
        route that dies on its own can be restarted via _pending_starts, which
        checks `route_id not in self._route_tasks`) and surfaces any exception
        instead of letting it sit silently on a dead task.
        """
        task = asyncio.create_task(self._run_route(route))
        self._route_tasks[route.id] = task
        task.add_done_callback(lambda t: self._on_route_task_done(route.id, t))
        return task

    def _on_route_task_done(self, route_id: str, task: asyncio.Task) -> None:
        # Only unregister if this exact task is still the current one (a restart
        # may have already replaced it).
        if self._route_tasks.get(route_id) is task:
            self._route_tasks.pop(route_id, None)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                logger.error(f"Route task {route_id} died: {exc}")

    async def _monitor_loop(self) -> None:
        """Monitor for pending route starts/stops from sync context.

        Guarded so a single transient error cannot permanently kill the loop —
        that would leave every future enable/disable/create queued in the
        _pending_* sets and never processed.
        """
        while self._running:
            try:
                # Process pending restarts first (stop then start atomically)
                while self._pending_restarts:
                    route_id = self._pending_restarts.pop()
                    route = self._routes.get(route_id)
                    if route and route.enabled:
                        await self._stop_route(route)
                        self._spawn_route_task(route)

                # Process pending starts
                while self._pending_starts:
                    route_id = self._pending_starts.pop()
                    route = self._routes.get(route_id)
                    if route and route.enabled and route_id not in self._route_tasks:
                        self._spawn_route_task(route)

                # Process pending stops
                while self._pending_stops:
                    route_id = self._pending_stops.pop()
                    route = self._routes.get(route_id)
                    if route:
                        await self._stop_route(route)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Route monitor loop error (continuing): {e}")

            await asyncio.sleep(0.1)

    async def start(self) -> None:
        """Start the routing engine."""
        if self._running:
            return

        self._running = True

        # Start enabled routes
        for route in list(self._routes.values()):
            if route.enabled:
                self._spawn_route_task(route)

        # Start monitor loop for handling routes from sync context
        self._monitor_task = asyncio.create_task(self._monitor_loop())

        logger.info("Routing engine started")

    async def stop(self) -> None:
        """Stop the routing engine."""
        if not self._running:
            return

        self._running = False

        # Stop monitor task
        if self._monitor_task:
            self._monitor_task.cancel()
            try:
                await self._monitor_task
            except asyncio.CancelledError:
                pass
            self._monitor_task = None

        # Stop all routes
        for route in self._routes.values():
            await self._stop_route(route)

        self._route_tasks.clear()
        self._pending_starts.clear()
        self._pending_stops.clear()
        self._pending_restarts.clear()
        logger.info("Routing engine stopped")

    def load_routes(self, routes_data: list[dict[str, Any]]) -> None:
        """Load routes from configuration data."""
        for data in routes_data:
            try:
                route = Route.from_dict(data)
                self._routes[route.id] = route
                logger.info(f"Loaded route: {route.name}")
            except Exception as e:
                logger.error(f"Failed to load route: {e}")

    def save_routes(self) -> list[dict[str, Any]]:
        """Save routes to configuration data."""
        return [route.to_dict() for route in self._routes.values()]
