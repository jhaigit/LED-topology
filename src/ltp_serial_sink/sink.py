"""LTP Serial Sink - receives LED data via LTP protocol and outputs to serial.

Uses LTP Serial Protocol v2 for communication with the microcontroller.
"""

import asyncio
import logging
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable, TextIO
from uuid import UUID, uuid4

import numpy as np
from pydantic import BaseModel, Field

from libltp import (
    ActionControl,
    BooleanControl,
    ColorFormat,
    ControlRegistry,
    ControlValidationError,
    DataPacket,
    DeviceType,
    EnumControl,
    EnumOption,
    Message,
    MessageType,
    NumberControl,
    StringControl,
    SinkAdvertiser,
    capability_response,
    control_get_response,
    control_set_response,
    create_linear_topology,
    pixel_read_response,
    stream_setup_response,
)
from libltp.types import StreamAction
from libltp.transport import ControlServer, DataReceiver, StreamManager, enable_keepalive

from ltp_serial_sink.v2_renderer import V2Renderer, V2RendererConfig

logger = logging.getLogger(__name__)

# Pseudo-control exposing the device's EEPROM-backed instance name
# (CMD_SET_NAME). Not a firmware control id — handled specially on set.
DEVICE_NAME_CONTROL_ID = "device_name"
DEVICE_NAME_MAXLEN = 15  # bytes; matches DEVICE_NAME_MAXLEN in the sketches

# The device control that switches pixel input on: ltp_stream_serial on a
# Teensy 4.0 takes pixels only with it on. The sink switches it on when a
# stream is set up and back off when the last stream stops (owner,
# 2026-12-11: "yes, switch back off when the route stops"). Never saved to
# the device's EEPROM: a power cycle brings back the stored mode.
FRAME_BUFFER_CONTROL = "frame_buffer"

# Capability "stream_stop": a STOP ends only the stream it names, so the
# controller sends it even while another route uses this sink. Without it the
# controller holds the STOP back, as some sinks go dark on any STOP.
STREAM_STOP_SINGLE = "single"

# A stream whose controller has gone (its connection is closed) lapses when no
# pixel data has come for this long. Not at once: the controller reconnects
# after a hiccup with its routes still running.
ORPHAN_STREAM_TIMEOUT_S = 30.0
_GONE = SimpleNamespace(is_closed=True)  # stands for a connection that is gone


class SerialSinkConfig(BaseModel):
    """Configuration for serial LTP sink using v2 protocol."""

    # Device identity
    device_id: UUID = Field(default_factory=uuid4)
    name: str = "Serial LED Strip"
    description: str = ""

    # Display configuration
    device_type: DeviceType = DeviceType.STRING
    pixels: int = 0  # 0 = auto-detect from device
    dimensions: list[int] = Field(default_factory=list)  # Empty = auto-detect
    color_format: ColorFormat = ColorFormat.RGB
    max_refresh_hz: int = 60

    # Network
    control_port: int = 0  # 0 = auto
    data_port: int = 0

    # Serial settings (v2 protocol)
    port: str = ""
    baudrate: int = 115200
    timeout: float = 2.0

    # Debug options
    debug: bool = False  # Show packets sent/received
    debug_file: TextIO | None = None

    # Test mode
    no_serial: bool = False  # Run without serial device (network test only)

    # Layer 2 device auth (proposal §2). psk is a 32-hex-char (16-byte) key;
    # empty = Level 0 (open). read_open lets discovery/dashboards read
    # without a claim.
    auth_psk: str = ""
    auth_read_open: bool = True

    model_config = {"arbitrary_types_allowed": True}


class SerialSink:
    """LTP Sink with serial output backend using v2 protocol.

    This sink:
    - Receives LED data via LTP network protocol
    - Outputs to a microcontroller using LTP Serial Protocol v2
    - Exposes device controls (brightness, gamma) via the network protocol
    """

    def __init__(
        self,
        config: SerialSinkConfig | None = None,
        renderer: V2Renderer | None = None,
    ):
        """renderer: an optional pre-opened V2Renderer to adopt. Used by fleet
        mode, which probes the device during discovery — reusing that
        connection avoids a second port open (each open resets AVR boards via
        DTR and costs the bootloader delay)."""
        self.config = config or SerialSinkConfig()

        # Network components
        self._advertiser: SinkAdvertiser | None = None
        self._control_server: ControlServer | None = None
        self._data_receiver: DataReceiver | None = None
        self._stream_manager = StreamManager()
        # The sink switched FRAME_BUFFER_CONTROL on for the streams it has,
        # and is to switch it off after them. False when it was on already,
        # or when someone set it by hand since.
        self._pixel_input_switched_on = False
        # The control connection each stream was set up on, when that was
        # first seen closed, and the streams that lapsed because of it.
        self._stream_conns: dict[str, Any] = {}
        self._orphaned_since: dict[str, float] = {}
        self._lapsed_streams: set[str] = set()
        self._lapse_switched_off = False  # lapsing switched FRAME_BUFFER_CONTROL off
        self._last_data_time = 0.0  # time.monotonic()

        # Layer 2 device-auth guard (inert unless a PSK is configured).
        from libltp.deviceauth import DeviceAuthGuard

        psk = bytes.fromhex(self.config.auth_psk) if self.config.auth_psk else None
        self._auth_guard = DeviceAuthGuard(
            psk=psk,
            device_id=str(self.config.device_id),
            read_open=self.config.auth_read_open,
        )

        # Serial renderer (v2 protocol) - only if not in no_serial mode
        if self.config.no_serial:
            self._renderer = None
        elif renderer is not None:
            self._renderer = renderer
        else:
            renderer_config = V2RendererConfig(
                port=self.config.port,
                baudrate=self.config.baudrate,
                timeout=self.config.timeout,
                debug=self.config.debug,
                debug_file=self.config.debug_file or sys.stderr,
                auto_show=True,
            )
            self._renderer = V2Renderer(renderer_config)

        # Controls registry - will be populated after device connection
        self._controls = ControlRegistry()
        self._setup_local_controls()

        # Called with the device's new reported name after a successful
        # CMD_SET_NAME. Fleet mode uses it to re-advertise the sink under the
        # new name (its advertised name derives from the device name).
        self.on_device_renamed: Callable[[str], None] | None = None

        # Actual pixel count (may be updated from device)
        self._pixel_count = self.config.pixels
        self._dimensions = self.config.dimensions.copy() if self.config.dimensions else []
        self._topology = None
        self._device_type = self.config.device_type

        # State
        self._running = False
        self._pixel_buffer: np.ndarray | None = None
        self._reconnect_task: asyncio.Task | None = None
        self._stats_task: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

        # Serial render thread with frame dropping
        self._render_thread: threading.Thread | None = None
        self._render_lock = threading.Lock()
        self._render_event = threading.Event()
        self._pending_frame: np.ndarray | None = None
        self._render_running = False

        # Data packet statistics
        self._packet_count = 0
        self._packet_bytes = 0
        self._frames_dropped = 0
        self._frames_rendered = 0
        self._last_stats_time = 0.0
        self._last_stats_packets = 0
        self._last_stats_bytes = 0

    def _setup_local_controls(self) -> None:
        """Set up local controls (not from device)."""
        self._controls.register(
            BooleanControl(
                id="test_mode",
                name="Test Mode",
                description="Display test pattern instead of input",
                value=False,
                group="general",
            )
        )

    def _setup_device_controls(self) -> None:
        """Set up controls based on connected device capabilities."""
        if self._renderer is None:
            return

        # Dynamically create controls from the device's advertised controls
        for ctrl_id, device_ctrl in self._renderer.controls.items():
            # Get current value from device
            current_value = self._renderer.get_control(ctrl_id)

            # Create appropriate control type based on device control type
            # Use the device's control name directly (no hardcoded transformation)
            ctrl_name = device_ctrl.name

            if device_ctrl.control_type == "bool":
                self._controls.register(
                    BooleanControl(
                        id=device_ctrl.name,
                        name=ctrl_name,
                        description=device_ctrl.description,
                        value=bool(current_value) if current_value is not None else False,
                        group="hardware",
                    )
                )
            elif device_ctrl.control_type in ("uint8", "uint16"):
                # Special handling for gamma (stored as value * 10)
                if device_ctrl.name == "gamma":
                    value = float(current_value) / 10.0 if current_value else 2.2
                    min_val = float(device_ctrl.min_value) / 10.0 if device_ctrl.min_value else 1.0
                    max_val = float(device_ctrl.max_value) / 10.0 if device_ctrl.max_value else 3.0
                    step = 0.1
                else:
                    value = float(current_value) if current_value is not None else 0.0
                    min_val = (
                        float(device_ctrl.min_value) if device_ctrl.min_value is not None else 0.0
                    )
                    max_val = (
                        float(device_ctrl.max_value) if device_ctrl.max_value is not None else 255.0
                    )
                    step = 1.0

                self._controls.register(
                    NumberControl(
                        id=device_ctrl.name,
                        name=ctrl_name,
                        description=device_ctrl.description,
                        value=value,
                        min=min_val,
                        max=max_val,
                        step=step,
                        group="hardware",
                    )
                )
            elif device_ctrl.control_type == "enum":
                # Create enum options from parsed {value, label} dicts
                options = [
                    EnumOption(value=str(ev["value"]), label=ev["label"])
                    for ev in device_ctrl.enum_values
                ]
                # Map numeric current value to the matching option's string value
                str_value = str(current_value) if current_value is not None else "0"
                # Verify it matches a known option, else use first
                known_values = {str(ev["value"]) for ev in device_ctrl.enum_values}
                if str_value not in known_values and options:
                    str_value = options[0].value

                self._controls.register(
                    EnumControl(
                        id=device_ctrl.name,
                        name=ctrl_name,
                        description=device_ctrl.description,
                        value=str_value,
                        options=options,
                        group="hardware",
                    )
                )
            elif device_ctrl.control_type == "action":
                self._controls.register(
                    ActionControl(
                        id=device_ctrl.name,
                        name=ctrl_name,
                        description=device_ctrl.description,
                        group="hardware",
                    )
                )

        # Device instance name (EEPROM-backed). Only offered when the device
        # reports one, i.e. firmware with CMD_SET_NAME support.
        device_info = self._renderer.device_info
        if device_info is not None and device_info.device_name:
            self._controls.register(
                StringControl(
                    id=DEVICE_NAME_CONTROL_ID,
                    name="Device Name",
                    description=(
                        "Name stored in the device's EEPROM "
                        f"(max {DEVICE_NAME_MAXLEN} bytes; empty restores the factory default)"
                    ),
                    value=device_info.device_name,
                    maxLength=DEVICE_NAME_MAXLEN,
                    group="hardware",
                )
            )

        logger.info(
            f"Device controls registered: {[c.id for c in self._controls._controls.values()]}"
        )

    def _update_from_device(self) -> None:
        """Update configuration from connected device."""
        if self._renderer is None:
            return
        device_info = self._renderer.device_info
        if not device_info:
            return

        # Update pixel count if not specified in config
        if self.config.pixels == 0:
            self._pixel_count = device_info.total_pixels
            logger.info(f"Auto-detected {self._pixel_count} pixels from device")
        else:
            self._pixel_count = self.config.pixels

        # Update dimensions from device if not specified in config
        if not self._dimensions:
            if device_info.is_matrix:
                w, h = device_info.dimensions
                if w * h <= self._pixel_count:
                    self._dimensions = [w, h]
                    self._device_type = DeviceType.MATRIX
                    logger.info(f"Auto-detected matrix dimensions: {w}x{h}")
                else:
                    logger.warning(
                        f"Ignoring nonsensical matrix dimensions {w}x{h} "
                        f"({w * h} pixels) for {self._pixel_count}-pixel device"
                    )
                    self._dimensions = [self._pixel_count]
            else:
                self._dimensions = [self._pixel_count]

        # Create topology
        if len(self._dimensions) == 1:
            self._topology = create_linear_topology(self._dimensions[0])
        else:
            from libltp import create_matrix_topology

            self._topology = create_matrix_topology(self._dimensions[0], self._dimensions[1])
            self._device_type = DeviceType.MATRIX

        # Initialize pixel buffer
        self._pixel_buffer = np.zeros(
            (self._pixel_count, self.config.color_format.bytes_per_pixel),
            dtype=np.uint8,
        )

        # Setup device controls
        self._setup_device_controls()

        # Setup input event callback
        self._renderer.set_input_event_callback(self._handle_input_event)

    def _on_device_reset(self) -> None:
        """Handle device reset detection - refresh controls from device."""
        logger.info("Device reset detected, refreshing controls")
        self._setup_device_controls()
        self._restore_pixel_input()
        self._broadcast_controls(self._controls.get_values())

    def _handle_input_event(
        self,
        input_id: int,
        input_name: str,
        input_type: str,
        value: Any,
        timestamp: int,
    ) -> None:
        """Handle input event from device and broadcast to clients."""
        logger.info(f"Input event: {input_name} ({input_type}) = {value}")

        # Broadcast to connected clients
        if self._control_server:
            from libltp import input_event

            msg = input_event(input_id, input_name, input_type, value, timestamp)
            # Run broadcast in the event loop
            asyncio.run_coroutine_threadsafe(
                self._control_server.broadcast(msg),
                self._loop,
            )

    def _handle_message(self, message: Message, conn: Any = None) -> Message | None:
        """Handle incoming control channel messages.

        conn is the ControlConnection (present because the guard needs the
        peer IP for data-plane binding). The auth guard runs first: it
        consumes handshake messages, rejects unauthorized privileged
        commands, and strips the auth envelope from authorized ones."""
        logger.debug(f"Handling message: {message.type}")

        peer_ip = getattr(conn, "peer_ip", None)
        guard_response = self._auth_guard.handle_message(message, peer_ip)
        if guard_response is not None:
            return guard_response

        # Data-plane binding: an authorized stream_setup fixes which source IP
        # the UDP receiver will accept frames from (the claim owner's peer).
        if (
            message.type == MessageType.STREAM_SETUP
            and self._auth_guard.enabled
            and self._data_receiver is not None
        ):
            self._data_receiver.bind_source(self._auth_guard.owner_ip)

        if message.type == MessageType.CAPABILITY_REQUEST:
            return self._handle_capability_request(message)
        elif message.type == MessageType.STREAM_SETUP:
            return self._handle_stream_setup(message, conn)
        elif message.type == MessageType.STREAM_CONTROL:
            return self._handle_stream_control(message)
        elif message.type == MessageType.CONTROL_GET:
            return self._handle_control_get(message)
        elif message.type == MessageType.CONTROL_SET:
            return self._handle_control_set(message)
        elif message.type == MessageType.PIXEL_READ:
            return self._handle_pixel_read(message)

        return None

    def _handle_capability_request(self, message: Message) -> Message:
        """Handle capability request."""
        from libltp.topology import TopologyMapper

        # Use topology if available
        topology_dict = {}
        if self._topology:
            mapper = TopologyMapper(self._topology)
            topology_dict = mapper.to_dict()

        device_info = {
            "id": str(self.config.device_id),
            "name": self.config.name,
            "description": self.config.description,
            "type": self._device_type.value,
            "pixels": self._pixel_count,
            "dimensions": self._dimensions or [self._pixel_count],
            "topology": topology_dict,
            "color_formats": [self.config.color_format.name.lower()],
            "max_refresh_hz": self.config.max_refresh_hz,
            "protocol_version": "0.1",
            "controls": self._controls.to_list(),
            "auth": self._auth_guard.auth_info(),
            "stream_stop": STREAM_STOP_SINGLE,
            "backend": {
                "type": "serial_v2" if not self.config.no_serial else "no_serial",
                "port": self.config.port,
                "baudrate": self.config.baudrate,
                "connected": self._renderer.is_connected() if self._renderer else False,
            },
        }

        # Add device info if connected
        if self._renderer and self._renderer.device_info:
            device_info["backend"]["firmware"] = self._renderer.device_info.firmware_version
            device_info["backend"]["device_name"] = self._renderer.device_info.device_name

        # A pattern-only device takes no pixel stream; say so, so a controller
        # can tell why stream setup is refused.
        if self._renderer is not None and not getattr(self._renderer, "accepts_pixels", True):
            device_info["pixel_input"] = False

        # Add build info if available
        if self._renderer and self._renderer.build_info:
            build = self._renderer.build_info
            if build.firmware_name:
                device_info["firmware_name"] = build.firmware_name
            if build.git_commit:
                device_info["git_commit"] = build.git_commit
            if build.build_date:
                device_info["build_date"] = build.build_date

        # Add inputs if available
        if self._renderer and self._renderer.inputs:
            device_info["inputs"] = [
                {
                    "id": inp.id,
                    "name": inp.name,
                    "type": inp.input_type,
                    "value": inp.value,
                }
                for inp in self._renderer.inputs.values()
            ]

        return capability_response(message.seq, device_info)

    def _handle_stream_setup(self, message: Message, conn: Any = None) -> Message:
        """Handle stream setup request."""
        # Whether the device takes pixels was read when it was connected, and
        # a device can change its mind since (the frame_buffer control of
        # ltp_stream_serial on a Teensy 4.0): ask it now, so that a route made
        # after the switch works without restarting this sink. If it does not
        # answer, what is known stands.
        refresh = getattr(self._renderer, "refresh_device_info", None)
        if refresh is not None:
            refresh()

        # A pattern-only device (ltp_stream_serial firmware) shows its own
        # patterns and drops pixel data. One that can be switched to take
        # pixels is switched; otherwise the stream is refused rather than
        # frames accepted that would go nowhere.
        if self._renderer is not None and not getattr(self._renderer, "accepts_pixels", True):
            switchable = self._frame_buffer_control_id() is not None
            if not (switchable and self._switch_pixel_input_on()):
                if switchable:
                    reason = (f"The device refused to switch {FRAME_BUFFER_CONTROL} on, which it "
                              "needs to accept a pixel stream (ltp_stream_serial: WS2812 and at "
                              "most 256 LEDs)")
                else:
                    reason = ("This device generates its own patterns and does not accept a "
                              "pixel stream")
                logger.warning(f"Stream setup refused: {reason}")
                return Message(
                    MessageType.STREAM_SETUP_RESPONSE,
                    message.seq,
                    status="error",
                    error="NOT_SUPPORTED",
                    message=reason,
                )

        if self._data_receiver is None:
            logger.warning("Data receiver not initialized")

        # Create stream
        stream_id = self._stream_manager.create_stream(
            receiver=self._data_receiver,
            color_format=self.config.color_format,
        )
        self._stream_manager.start_stream(stream_id)
        if conn is not None:
            self._stream_conns[stream_id] = conn

        return stream_setup_response(
            message.seq,
            status="ok",
            udp_port=self._data_receiver.actual_port if self._data_receiver else 0,
            stream_id=stream_id,
        )

    def _handle_stream_control(self, message: Message) -> Message:
        """Handle stream control request (start/stop/pause)."""
        stream_id = message.data.get("stream_id")
        action_str = message.data.get("action", "start")
        logger.info(f"STREAM_CONTROL received: stream_id={stream_id}, action={action_str}")
        action = StreamAction(action_str)

        if action == StreamAction.START:
            self._stream_manager.start_stream(stream_id)
            logger.info(f"Started stream: {stream_id}")
        elif action == StreamAction.STOP:
            logger.info(f"Processing STOP for stream {stream_id}")
            self._stream_manager.stop_stream(stream_id)
            self._stream_conns.pop(stream_id, None)
            self._orphaned_since.pop(stream_id, None)
            self._lapsed_streams.discard(stream_id)
            if self._renderer:
                self._renderer.clear()
            logger.info(f"Stopped stream: {stream_id}, renderer cleared")
            if not self._stream_manager.active_streams:
                self._switch_pixel_input_back()
        elif action == StreamAction.PAUSE:
            logger.info(f"Paused stream: {stream_id}")

        return Message(
            MessageType.STREAM_CONTROL_RESPONSE,
            message.seq,
            status="ok",
            stream_id=stream_id,
        )

    def _handle_control_get(self, message: Message) -> Message:
        """Handle control get request."""
        ids = message.data.get("ids")
        values = self._controls.get_values(ids)
        return control_get_response(message.seq, "ok", values)

    def _handle_control_set(self, message: Message) -> Message:
        """Handle control set request."""
        values = message.data.get("values", {})
        applied = {}
        errors = {}

        for control_id, value in values.items():
            if control_id == FRAME_BUFFER_CONTROL:
                # Set by hand: from now on it is the owner's, and stays as
                # they leave it when the streams stop.
                self._pixel_input_switched_on = False

            if control_id == DEVICE_NAME_CONTROL_ID and self._renderer is not None:
                new_name = self._set_device_name(value)
                if new_name is None:
                    errors[control_id] = "Failed to set device name"
                else:
                    applied[control_id] = new_name
                continue

            # Check if this is a hardware control by looking it up in the renderer
            device_ctrl = None
            device_ctrl_id = None
            if self._renderer is not None:
                for ctrl_id, ctrl in self._renderer.controls.items():
                    if ctrl.name == control_id:
                        device_ctrl = ctrl
                        device_ctrl_id = ctrl_id
                        break

            # Handle hardware controls - forward to device
            if device_ctrl is not None:

                try:
                    # Convert value based on control type
                    if device_ctrl.control_type == "bool":
                        device_value = 1 if value else 0
                        result = self._renderer.set_control(device_ctrl_id, device_value)
                        applied_value = bool(device_value)
                    elif device_ctrl.name == "gamma":
                        # Gamma is stored as value * 10
                        device_value = int(float(value) * 10)
                        result = self._renderer.set_control(device_ctrl_id, device_value)
                        applied_value = float(value)
                    elif device_ctrl.control_type == "enum":
                        # Map string option value to numeric device value
                        device_value = 0
                        for ev in device_ctrl.enum_values:
                            if str(ev["value"]) == str(value):
                                device_value = ev["value"]
                                break
                        result = self._renderer.set_control(device_ctrl_id, device_value)
                        applied_value = value
                    elif device_ctrl.control_type == "action":
                        # Action controls trigger immediately, no persistent value
                        result = self._renderer.set_control(device_ctrl_id, 1)
                        applied_value = True
                        if result:
                            applied[control_id] = applied_value
                            logger.info(f"Triggered action {control_id}")
                        else:
                            errors[control_id] = "Failed to trigger action on device"
                        continue  # Skip the normal value update flow
                    else:
                        # Numeric control (integer)
                        device_value = int(float(value))
                        result = self._renderer.set_control(device_ctrl_id, device_value)
                        applied_value = device_value

                    if result:
                        # Query actual value from device to confirm what was set
                        # (device may reject invalid values like out-of-range local_mode)
                        actual_value = self._renderer.get_control(device_ctrl_id)
                        if actual_value is not None:
                            # Convert back to the appropriate type for the control
                            if device_ctrl.control_type == "bool":
                                applied_value = bool(actual_value)
                            elif device_ctrl.name == "gamma":
                                applied_value = float(actual_value) / 10.0
                            elif device_ctrl.control_type == "enum":
                                # Map numeric value back to string option value
                                for ev in device_ctrl.enum_values:
                                    if ev["value"] == actual_value:
                                        applied_value = str(ev["value"])
                                        break
                            else:
                                applied_value = int(actual_value)

                        self._controls.set_value(control_id, applied_value)
                        applied[control_id] = applied_value
                        logger.info(f"Set control {control_id}={applied_value}")
                    else:
                        errors[control_id] = "Failed to set on device"
                except Exception as e:
                    errors[control_id] = str(e)

            else:
                # Local control
                try:
                    self._controls.set_value(control_id, value)
                    applied[control_id] = self._controls.get_value(control_id)
                    logger.info(f"Set control {control_id}={applied[control_id]}")
                except Exception as e:
                    errors[control_id] = str(e)

        status = "ok" if not errors else "partial"
        return control_set_response(message.seq, status, applied, errors or None)

    # --- pixel input on a device that can switch it -------------------------

    def _frame_buffer_control_id(self) -> int | None:
        """The device's id for FRAME_BUFFER_CONTROL, or None if it has none."""
        if self._renderer is None:
            return None
        for ctrl_id, ctrl in self._renderer.controls.items():
            if ctrl.name == FRAME_BUFFER_CONTROL:
                return ctrl_id
        return None

    def _set_frame_buffer(self, on: bool) -> bool:
        """Set FRAME_BUFFER_CONTROL on the device, then ask the device again
        whether it takes pixels. False if it has no such control or did not
        take the value."""
        ctrl_id = self._frame_buffer_control_id()
        if ctrl_id is None or not self._renderer.set_control(ctrl_id, 1 if on else 0):
            return False
        refresh = getattr(self._renderer, "refresh_device_info", None)
        if refresh is not None:
            refresh()
        # What the Sinks page shows, and anyone listening for changes.
        if self._controls.get(FRAME_BUFFER_CONTROL) is not None:
            self._controls.set_value(FRAME_BUFFER_CONTROL, on)
        self._broadcast_controls({FRAME_BUFFER_CONTROL: on})
        return True

    def _switch_pixel_input_on(self) -> bool:
        """Switch FRAME_BUFFER_CONTROL on for a stream. True if the device
        now takes pixels."""
        if not self._set_frame_buffer(True) or not self._renderer.accepts_pixels:
            return False
        self._pixel_input_switched_on = True
        logger.info(f"Switched {FRAME_BUFFER_CONTROL} on for the stream")
        return True

    def _switch_pixel_input_back(self) -> None:
        """The streams have stopped: switch FRAME_BUFFER_CONTROL off again if
        this sink switched it on, so the device goes back to its patterns."""
        if not self._pixel_input_switched_on:
            return
        self._pixel_input_switched_on = False
        if self._set_frame_buffer(False):
            logger.info(f"Switched {FRAME_BUFFER_CONTROL} off: the streams have stopped")
        else:
            logger.warning(f"Could not switch {FRAME_BUFFER_CONTROL} off after the streams")

    def _lapse_orphaned_streams(self, now: float) -> None:
        """Stop the streams whose controller went away without stopping them
        (it was restarted, or the network went). now: time.monotonic()."""
        lapsed = []
        for stream_id, conn in self._stream_conns.items():
            if not conn.is_closed:
                continue
            since = self._orphaned_since.setdefault(stream_id, now)
            if now - max(since, self._last_data_time) >= ORPHAN_STREAM_TIMEOUT_S:
                lapsed.append(stream_id)
        if not lapsed:
            return

        for stream_id in lapsed:
            logger.info(f"Stream {stream_id} lapsed: its controller is gone and no data comes")
            self._stream_manager.stop_stream(stream_id)
            del self._stream_conns[stream_id]
            del self._orphaned_since[stream_id]
            self._lapsed_streams.add(stream_id)
        if not self._stream_manager.active_streams:
            self._lapse_switched_off = self._pixel_input_switched_on
            self._switch_pixel_input_back()

    def _resume_lapsed_streams(self) -> None:
        """Data comes again after all streams had lapsed: the route was still
        there, with a source that had nothing to send. The streams stay
        without a connection, so they lapse again when the data ends."""
        now = time.monotonic()
        for stream_id in self._lapsed_streams:
            logger.info(f"Stream {stream_id} resumed: data comes again")
            self._stream_manager.start_stream(stream_id)
            self._stream_conns[stream_id] = _GONE
            self._orphaned_since[stream_id] = now
        self._lapsed_streams.clear()
        if self._lapse_switched_off:
            self._lapse_switched_off = False
            self._switch_pixel_input_on()

    def _restore_pixel_input(self) -> None:
        """The device restarted or was connected again, and comes up in the
        mode it has stored. If a stream this sink switched it on for is still
        running, switch it on again, or the stream's frames would be dropped."""
        if (
            not self._pixel_input_switched_on
            or not self._stream_manager.active_streams
            or self._renderer is None
            or self._renderer.accepts_pixels
        ):
            return
        if self._set_frame_buffer(True) and self._renderer.accepts_pixels:
            logger.info(f"Switched {FRAME_BUFFER_CONTROL} on again after the device restarted")
        else:
            logger.warning(f"Could not switch {FRAME_BUFFER_CONTROL} on again after the device "
                           "restarted: the stream's frames are dropped until it is set up again")

    def _broadcast_controls(self, values: dict[str, Any]) -> None:
        """Tell connected controllers that control values changed. Safe from
        any thread; nothing to do before the sink has started."""
        if self._control_server is None or self._loop is None or self._loop.is_closed():
            return
        from libltp import control_changed

        asyncio.run_coroutine_threadsafe(
            self._control_server.broadcast(control_changed(values)), self._loop
        )

    def _set_device_name(self, value: Any) -> str | None:
        """Persist a new instance name on the device and propagate it.

        Returns the name the device reports afterwards (it may differ from the
        request: the firmware truncates to 15 bytes and an empty request
        restores the factory default), or None if the device refused/failed.
        """
        assert self._renderer is not None
        requested = str(value).strip()
        new_name = self._renderer.set_name(requested)
        if new_name is None:
            return None

        try:
            self._controls.set_value(DEVICE_NAME_CONTROL_ID, new_name)
        except (KeyError, ControlValidationError):
            # Control not registered yet (older firmware path); nothing to sync.
            pass
        logger.info(f"Device renamed to {new_name!r}")

        if self.on_device_renamed is not None:
            try:
                self.on_device_renamed(new_name)
            except Exception as e:
                logger.warning(f"on_device_renamed callback failed: {e}")
        return new_name

    async def rename(self, new_name: str) -> None:
        """Change this sink's advertised name and re-announce it via mDNS.

        The controller keys devices by service name, so this shows up there
        as a goodbye for the old name and an add under the new one; it
        migrates the existing entry by device UUID rather than duplicating.
        """
        if new_name == self.config.name:
            return
        old_name = self.config.name
        self.config.name = new_name
        if self._advertiser is None:
            return
        await self._advertiser.stop()
        self._advertiser = self._build_advertiser()
        await self._advertiser.start()
        logger.info(f"Sink re-advertised: '{old_name}' -> '{new_name}'")

    def _handle_pixel_read(self, message: Message) -> Message:
        """Handle pixel read request — read actual pixels from device."""
        start = message.data.get("start", 0)
        count = message.data.get("count", 0)

        if self._renderer is not None and self._renderer.is_connected():
            pixels = self._renderer.get_pixels(start, count)
            if pixels is not None:
                return pixel_read_response(message.seq, "ok", pixels)

        return pixel_read_response(message.seq, "error", [])

    def _handle_data_packet(self, packet: DataPacket) -> None:
        """Handle incoming data packet.

        Supports chunked frames: large frames are split by the sender into
        multiple UDP packets, each with a chunk_index.  Chunk 0 starts a new
        frame, subsequent chunks fill in at offset chunk_index * MAX_CHUNK_PIXELS.
        The frame is submitted for rendering once all chunks have arrived
        (detected when the chunk fills up to the total pixel count).
        """
        from libltp import scale_buffer
        from libltp.types import MAX_CHUNK_PIXELS

        self._last_data_time = time.monotonic()

        # Only process data if there's an active stream
        if not self._stream_manager.active_streams and self._lapsed_streams:
            self._resume_lapsed_streams()
        if not self._stream_manager.active_streams:
            logger.debug("Ignoring data packet - no active streams")
            return

        if self._pixel_buffer is None:
            logger.warning("Pixel buffer not initialized")
            return

        # Update packet statistics
        pixel_count = packet.pixel_count
        packet_bytes = (
            len(packet.pixel_data) * packet.pixel_data.itemsize
            if hasattr(packet.pixel_data, "itemsize")
            else len(packet.pixel_data)
        )
        self._packet_count += 1
        self._packet_bytes += packet_bytes

        logger.debug(
            f"Data packet #{self._packet_count}: {pixel_count} pixels, "
            f"{packet_bytes} bytes, chunk={packet.chunk_index}, format={packet.color_format.name}"
        )

        # Get control values
        test_mode = self._controls.get_value("test_mode")

        incoming_pixels = packet.pixel_data
        chunk_idx = packet.chunk_index

        if chunk_idx == 0 and len(incoming_pixels) == self._pixel_count:
            # Single-packet frame (no chunking) — fast path
            self._pixel_buffer[:] = incoming_pixels
        elif chunk_idx >= 0 and len(incoming_pixels) < self._pixel_count:
            # Chunked frame — place at correct offset
            offset = chunk_idx * MAX_CHUNK_PIXELS
            end = min(offset + len(incoming_pixels), self._pixel_count)
            count = end - offset
            if count > 0:
                self._pixel_buffer[offset:end] = incoming_pixels[:count]
            # Don't submit frame until the last chunk fills the buffer
            if end < self._pixel_count:
                return
        else:
            # Fallback: scale if pixel count doesn't match
            if len(incoming_pixels) != self._pixel_count:
                if self._packet_count == 1:
                    logger.info(
                        f"Scaling incoming data: {len(incoming_pixels)} -> {self._pixel_count} pixels"
                    )
                incoming_pixels = scale_buffer(incoming_pixels, (self._pixel_count,), mode="fit")
            self._pixel_buffer[:] = incoming_pixels

        # Check test mode
        if test_mode:
            display_pixels = self._generate_test_pattern()
        else:
            display_pixels = self._pixel_buffer.copy()

        # Submit frame to render thread (with frame dropping)
        self._submit_frame(display_pixels)

    def _submit_frame(self, pixels: np.ndarray) -> None:
        """Submit a frame to the render thread."""
        with self._render_lock:
            if self._pending_frame is not None:
                self._frames_dropped += 1
                logger.debug(
                    f"Dropping frame (serial backlog), total dropped: {self._frames_dropped}"
                )

            self._pending_frame = pixels.copy()
            self._render_event.set()

    def _render_loop(self) -> None:
        """Render thread main loop."""
        if self.config.no_serial:
            logger.info("Render thread started (NO SERIAL - test mode)")
        else:
            logger.info("Serial render thread started (v2 protocol)")

        while self._render_running:
            if not self._render_event.wait(timeout=0.5):
                continue

            with self._render_lock:
                frame = self._pending_frame
                self._pending_frame = None
                self._render_event.clear()

            if frame is None:
                continue

            if self.config.no_serial:
                # No serial mode - just count frames
                self._frames_rendered += 1
                logger.info(
                    f"[NO SERIAL] Frame {self._frames_rendered}: {len(frame)} pixels received"
                )
            elif self._renderer and self._renderer.is_connected():
                try:
                    bytes_sent = self._renderer.render(frame)
                    self._frames_rendered += 1
                    logger.debug(f"Rendered frame {self._frames_rendered}, {bytes_sent} bytes sent")
                except Exception as e:
                    logger.error(f"Error rendering frame: {e}")

        logger.info("Render thread stopped")

    def _generate_test_pattern(self) -> np.ndarray:
        """Generate RGB sweep test pattern."""
        if self._pixel_buffer is None:
            return np.array([])

        pixels = np.zeros_like(self._pixel_buffer)

        for i in range(len(pixels)):
            phase = (i / len(pixels)) * 3
            if phase < 1:
                pixels[i] = [255, 0, 0]
            elif phase < 2:
                pixels[i] = [0, 255, 0]
            else:
                pixels[i] = [0, 0, 255]

        return pixels

    async def _broadcast_serial_state(self, connected: bool) -> None:
        """Broadcast serial connection state change to connected controllers."""
        if self._control_server:
            from libltp import control_changed

            msg = control_changed({"__serial_connected__": connected})
            await self._control_server.broadcast(msg)

    async def _serial_monitor(self) -> None:
        """Monitor serial connection and reconnect if needed."""
        # Skip if no serial mode
        if self.config.no_serial or self._renderer is None:
            logger.info("Serial monitor disabled (no_serial mode)")
            return

        reconnect_delay = 1.0
        max_delay = 30.0
        was_connected = self._renderer.is_connected()

        while self._running:
            now_connected = self._renderer.is_connected()

            if was_connected and not now_connected:
                logger.warning("Serial device disconnected")
                await self._broadcast_serial_state(False)

            if not now_connected:
                try:
                    self._renderer.open()
                    logger.info(f"Serial device connected via v2 protocol")
                    reconnect_delay = 1.0

                    # Set up reset callback to refresh controls when device resets
                    self._renderer.set_reset_callback(self._on_device_reset)

                    # Update config from device on connect/reconnect
                    self._update_from_device()
                    self._setup_device_controls()
                    self._restore_pixel_input()
                    self._broadcast_controls(self._controls.get_values())
                    was_connected = True
                    await self._broadcast_serial_state(True)

                except Exception as e:
                    if was_connected:
                        was_connected = False
                    logger.warning(f"Serial connection failed: {e}")
                    await asyncio.sleep(reconnect_delay)
                    reconnect_delay = min(reconnect_delay * 2, max_delay)
                    continue

            await asyncio.sleep(1.0)

    async def _stats_monitor(self) -> None:
        """Periodically log data packet statistics, and let streams lapse
        whose controller is gone."""
        self._last_stats_time = time.time()
        self._last_stats_packets = 0
        self._last_stats_bytes = 0
        stats_interval = 5.0

        while self._running:
            await asyncio.sleep(stats_interval)

            try:
                self._lapse_orphaned_streams(time.monotonic())
            except Exception as e:
                logger.error(f"Checking for orphaned streams failed: {e}")

            now = time.time()
            elapsed = now - self._last_stats_time

            if elapsed > 0:
                packets_delta = self._packet_count - self._last_stats_packets
                bytes_delta = self._packet_bytes - self._last_stats_bytes

                packets_per_sec = packets_delta / elapsed
                bytes_per_sec = bytes_delta / elapsed

                if bytes_per_sec > 1024 * 1024:
                    rate_str = f"{bytes_per_sec / 1024 / 1024:.2f} MB/s"
                elif bytes_per_sec > 1024:
                    rate_str = f"{bytes_per_sec / 1024:.2f} KB/s"
                else:
                    rate_str = f"{bytes_per_sec:.0f} B/s"

                if packets_delta > 0:
                    drop_rate = (self._frames_dropped / max(self._packet_count, 1)) * 100
                    logger.info(
                        f"Data stats: {packets_per_sec:.1f} packets/s, {rate_str}, "
                        f"rendered: {self._frames_rendered}, dropped: {self._frames_dropped} ({drop_rate:.1f}%)"
                    )

                self._last_stats_time = now
                self._last_stats_packets = self._packet_count
                self._last_stats_bytes = self._packet_bytes

    async def start(self) -> None:
        """Start the serial sink."""
        if self._running:
            return

        # Store event loop reference for input event callbacks from sync thread
        self._loop = asyncio.get_running_loop()

        if self.config.no_serial:
            logger.info(f"Starting serial sink: {self.config.name} (NO SERIAL - test mode)")
            # In no_serial mode, use configured values directly
            if self.config.pixels > 0:
                self._pixel_count = self.config.pixels
                self._dimensions = self.config.dimensions or [self._pixel_count]
                self._topology = create_linear_topology(self._pixel_count)
                self._pixel_buffer = np.zeros(
                    (self._pixel_count, self.config.color_format.bytes_per_pixel),
                    dtype=np.uint8,
                )
        else:
            logger.info(f"Starting serial sink: {self.config.name} (v2 protocol)")

        # Try to open serial port (unless no_serial mode). An adopted
        # renderer (fleet mode) is already open — don't reopen, which would
        # reset the device a second time.
        if self.config.port and self._renderer is not None:
            try:
                if self._renderer.is_connected():
                    logger.info("Serial device adopted (already connected)")
                else:
                    self._renderer.open()
                    logger.info(f"Serial device connected")
                self._update_from_device()
            except Exception as e:
                logger.warning(f"Could not open serial port: {e}")
                logger.info("Will retry in background...")

                # Use configured values if device not connected
                if self.config.pixels > 0:
                    self._pixel_count = self.config.pixels
                    self._dimensions = self.config.dimensions or [self._pixel_count]
                    self._topology = create_linear_topology(self._pixel_count)
                    self._pixel_buffer = np.zeros(
                        (self._pixel_count, self.config.color_format.bytes_per_pixel),
                        dtype=np.uint8,
                    )

        # Ensure we have at least some pixel count configured
        if self._pixel_count == 0:
            default_pixels = 60
            self._pixel_count = default_pixels
            self._dimensions = [default_pixels]
            self._topology = create_linear_topology(default_pixels)
            self._pixel_buffer = np.zeros(
                (default_pixels, self.config.color_format.bytes_per_pixel),
                dtype=np.uint8,
            )
            logger.warning(
                f"No pixel count configured and device not connected, using default: {default_pixels}"
            )

        # Start data receiver FIRST (must be ready before control server accepts connections)
        self._data_receiver = DataReceiver(port=self.config.data_port)
        self._data_receiver.handler = self._handle_data_packet
        await self._data_receiver.start()

        # Start control server
        self._control_server = ControlServer(
            port=self.config.control_port, handler=self._handle_message
        )
        # A controller that vanishes without closing its connection is noticed
        # by keep-alive; its streams can then lapse.
        self._control_server.on_connect(
            lambda conn: enable_keepalive(conn.writer.get_extra_info("socket"))
        )
        await self._control_server.start()

        # Start mDNS advertisement
        self._advertiser = self._build_advertiser()
        await self._advertiser.start()

        self._running = True

        # Start render thread
        self._render_running = True
        self._render_thread = threading.Thread(
            target=self._render_loop,
            name="serial-render-v2",
            daemon=True,
        )
        self._render_thread.start()

        # Start monitors
        self._reconnect_task = asyncio.create_task(self._serial_monitor())
        self._stats_task = asyncio.create_task(self._stats_monitor())

        if self.config.no_serial:
            logger.info(
                f"Serial sink started (NO SERIAL) - Control: {self._control_server.actual_port}, "
                f"Data: {self._data_receiver.actual_port}, Pixels: {self._pixel_count}"
            )
        else:
            logger.info(
                f"Serial sink started - Control: {self._control_server.actual_port}, "
                f"Data: {self._data_receiver.actual_port}, "
                f"Serial: {self.config.port} ({self.config.baudrate} baud)"
            )

    def _build_advertiser(self) -> SinkAdvertiser:
        assert self._control_server is not None
        return SinkAdvertiser(
            name=self.config.name.lower().replace(" ", "-"),
            port=self._control_server.actual_port,
            device_id=self.config.device_id,
            display_name=self.config.name,
            description=self.config.description,
            device_type=self._device_type,
            pixels=self._pixel_count,
            dimensions=self._dimensions,
            color_format=self.config.color_format,
            max_rate=self.config.max_refresh_hz,
            has_controls=True,
            auth="siphash" if self._auth_guard.enabled else "none",
        )

    async def stop(self) -> None:
        """Stop the serial sink."""
        if not self._running:
            return

        logger.info("Stopping serial sink")
        self._running = False

        if self._reconnect_task:
            self._reconnect_task.cancel()
            try:
                await self._reconnect_task
            except asyncio.CancelledError:
                pass
            self._reconnect_task = None

        if self._stats_task:
            self._stats_task.cancel()
            try:
                await self._stats_task
            except asyncio.CancelledError:
                pass
            self._stats_task = None

        self._render_running = False
        self._render_event.set()
        if self._render_thread:
            self._render_thread.join(timeout=2.0)
            self._render_thread = None

        logger.info(
            f"Final stats: {self._packet_count} packets, {self._packet_bytes} bytes received, "
            f"{self._frames_rendered} frames rendered, {self._frames_dropped} frames dropped"
        )

        if self._renderer:
            # Leave the device as it was before this sink's streams.
            self._switch_pixel_input_back()
            self._renderer.close()

        if self._advertiser:
            await self._advertiser.stop()

        if self._data_receiver:
            await self._data_receiver.stop()

        if self._control_server:
            await self._control_server.stop()

        logger.info("Serial sink stopped")

    async def run(self) -> None:
        """Run the sink until interrupted."""
        await self.start()
        try:
            while self._running:
                await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            pass
        finally:
            await self.stop()

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def control_port(self) -> int:
        return self._control_server.actual_port if self._control_server else 0

    @property
    def data_port(self) -> int:
        return self._data_receiver.actual_port if self._data_receiver else 0

    @property
    def serial_connected(self) -> bool:
        return self._renderer.is_connected() if self._renderer else False

    @property
    def pixel_count(self) -> int:
        return self._pixel_count

    def get_stats(self) -> dict[str, Any]:
        """Get sink statistics."""
        return {
            "running": self._running,
            "serial": self._renderer.get_stats() if self._renderer else {"mode": "no_serial"},
            "control_port": self.control_port,
            "data_port": self.data_port,
            "pixels": self._pixel_count,
            "packets_received": self._packet_count,
            "bytes_received": self._packet_bytes,
            "frames_rendered": self._frames_rendered,
            "frames_dropped": self._frames_dropped,
        }
