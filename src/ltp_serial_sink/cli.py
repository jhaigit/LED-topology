"""Command-line interface for LTP Serial Sink (v2 protocol)."""

import argparse
import asyncio
import logging
import signal
import socket
import sys
import time
from pathlib import Path

from libltp import ColorFormat, DeviceType
from libltp.config import load_yaml_config
from ltp_serial_sink.sink import SerialSink, SerialSinkConfig
from ltp_serial_sink.v2_renderer import V2Renderer, V2RendererConfig


def parse_args() -> argparse.Namespace:
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(
        prog="ltp-serial-sink",
        description="LTP Serial Sink - LED data sink using v2 binary protocol",
    )

    parser.add_argument(
        "--config",
        "-c",
        type=Path,
        help="Path to YAML configuration file",
    )
    parser.add_argument(
        "--name",
        "-n",
        type=str,
        default="Serial LED Strip",
        help="Device name (default: Serial LED Strip)",
    )
    parser.add_argument(
        "--description",
        type=str,
        default="",
        help="Device description",
    )
    parser.add_argument(
        "--port",
        "-p",
        type=str,
        help="Serial port path (required unless using config file)",
    )
    parser.add_argument(
        "--baudrate",
        "-b",
        type=int,
        default=115200,
        help="Baud rate (default: 115200)",
    )
    parser.add_argument(
        "--pixels",
        type=int,
        default=0,
        help="Number of pixels (default: auto-detect from device)",
    )
    parser.add_argument(
        "--dimensions",
        "-d",
        type=str,
        help="Dimensions (e.g., '160' or '16x10')",
    )
    parser.add_argument(
        "--color-format",
        type=str,
        choices=["rgb", "rgbw"],
        default="rgb",
        help="Color format (default: rgb)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=2.0,
        help="Serial timeout in seconds (default: 2.0)",
    )
    parser.add_argument(
        "--log-level",
        type=str,
        choices=["debug", "info", "warning", "error"],
        default="info",
        help="Logging level (default: info)",
    )
    parser.add_argument(
        "--fleet",
        action="store_true",
        help="Fleet mode: probe serial ports for LTP devices and run one sink "
        "per device found (names/descriptions come from the devices; see "
        "configs/serial-fleet-example.yaml for scan filters and overrides)",
    )
    parser.add_argument(
        "--list-ports",
        action="store_true",
        help="List available serial ports and exit",
    )
    parser.add_argument(
        "--test",
        action="store_true",
        help="Test serial connection and exit",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Enable verbose logging (same as --log-level debug)",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Show serial protocol packets sent/received",
    )
    parser.add_argument(
        "--no-serial",
        action="store_true",
        help="Run without serial device (for testing network data flow)",
    )
    parser.add_argument(
        "--enroll-status",
        action="store_true",
        help="Show this fleet's enrollment identity (fingerprint) and trust "
        "state, then exit",
    )
    parser.add_argument(
        "--enroll-reset",
        action="store_true",
        help="Clear the pinned controller so a new controller can enroll "
        "(trust-on-first-use reset), then exit",
    )

    return parser.parse_args()


# The sections of the serial sink's config file that load_config reads (see
# libltp.config: one left empty is empty, not None).
CONFIG_MAPPINGS = ("device", "display", "auth", "serial")


def load_config(path: Path) -> SerialSinkConfig:
    """Load configuration from YAML file."""
    data = load_yaml_config(path, CONFIG_MAPPINGS)

    config_dict = {}

    if "device" in data:
        device = data["device"]
        if "id" in device and device["id"] != "auto":
            from uuid import UUID

            config_dict["device_id"] = UUID(device["id"])
        if "name" in device:
            config_dict["name"] = device["name"]
        if "description" in device:
            config_dict["description"] = device["description"]

    if "display" in data:
        display = data["display"]
        if "type" in display:
            config_dict["device_type"] = DeviceType(display["type"])
        if "pixels" in display:
            config_dict["pixels"] = display["pixels"]
        if "dimensions" in display:
            config_dict["dimensions"] = display["dimensions"]
        if "color_format" in display:
            config_dict["color_format"] = ColorFormat[display["color_format"].upper()]
        if "max_refresh_hz" in display:
            config_dict["max_refresh_hz"] = display["max_refresh_hz"]

    if "auth" in data:
        auth = data["auth"]
        if "psk" in auth:
            config_dict["auth_psk"] = auth["psk"]
        if "read_open" in auth:
            config_dict["auth_read_open"] = auth["read_open"]

    if "serial" in data:
        serial = data["serial"]
        if "port" in serial:
            config_dict["port"] = serial["port"]
        if "baudrate" in serial:
            config_dict["baudrate"] = serial["baudrate"]
        if "baud" in serial:  # Legacy support
            config_dict["baudrate"] = serial["baud"]
        if "timeout" in serial:
            config_dict["timeout"] = serial["timeout"]
        if "debug" in serial:
            config_dict["debug"] = serial["debug"]

    return SerialSinkConfig(**config_dict)


def config_from_args(args: argparse.Namespace) -> SerialSinkConfig:
    """Create configuration from command line arguments."""
    # Parse dimensions
    pixels = args.pixels
    dimensions = []

    if args.dimensions:
        parts = args.dimensions.lower().split("x")
        dimensions = [int(p) for p in parts]
        if len(dimensions) > 1:
            pixels = dimensions[0] * dimensions[1]
        else:
            pixels = dimensions[0]
    elif pixels > 0:
        dimensions = [pixels]

    # Map color format
    color_map = {
        "rgb": ColorFormat.RGB,
        "rgbw": ColorFormat.RGBW,
    }

    return SerialSinkConfig(
        name=args.name,
        description=args.description,
        port=args.port or "",
        baudrate=args.baudrate,
        timeout=args.timeout,
        pixels=pixels,
        dimensions=dimensions,
        color_format=color_map.get(args.color_format, ColorFormat.RGB),
        debug=args.debug,
        no_serial=getattr(args, "no_serial", False),
    )


def list_ports() -> None:
    """Print available serial ports."""
    ports = V2Renderer.list_ports()

    if not ports:
        print("No serial ports found.")
        return

    print("Available serial ports:")
    print()
    for port in ports:
        print(f"  {port['device']}")
        if port["description"] and port["description"] != port["device"]:
            print(f"    Description: {port['description']}")
        if port["hwid"] and port["hwid"] != "n/a":
            print(f"    Hardware ID: {port['hwid']}")
        print()


def test_connection(config: SerialSinkConfig) -> bool:
    """Test serial connection with v2 protocol."""
    print(f"Testing serial connection to {config.port} at {config.baudrate} baud...")
    print(f"Using LTP Serial Protocol v2")
    print()

    renderer_config = V2RendererConfig(
        port=config.port,
        baudrate=config.baudrate,
        timeout=config.timeout,
        debug=config.debug,
        debug_file=sys.stderr,
    )

    renderer = V2Renderer(renderer_config)

    try:
        renderer.open()
        print("  Port opened successfully")
    except Exception as e:
        print(f"  ERROR: Could not open port: {e}")
        return False

    # Show device info
    device_info = renderer.device_info
    if device_info:
        print(f"  Device: {device_info.device_name or 'Unknown'}")
        print(f"  Firmware: v{device_info.firmware_version}")
        print(f"  Pixels: {device_info.total_pixels}")
        if device_info.is_matrix:
            print(f"  Matrix: {device_info.matrix_width}x{device_info.matrix_height}")
        print(f"  Strips: {device_info.strip_count}")
        print()

        # Show capabilities
        print("  Capabilities:")
        print(f"    Brightness: {device_info.has_brightness}")
        print(f"    Gamma: {device_info.has_gamma}")
        print(f"    RLE: {device_info.has_rle}")
        print()

    # Send test pattern
    print("  Sending test pattern...")
    pixel_count = renderer.pixel_count or 160

    # Red, green, blue sections
    renderer.fill(255, 0, 0)  # All red first
    time.sleep(0.5)
    renderer.fill(0, 255, 0)  # All green
    time.sleep(0.5)
    renderer.fill(0, 0, 255)  # All blue
    time.sleep(0.5)

    print()
    print("  Pattern sent. Check your LED strip for red/green/blue sequence.")
    print()

    # Clear after a moment
    time.sleep(1)
    print("  Clearing strip...")
    renderer.fill(0, 0, 0)

    renderer.close()
    print()
    print("SUCCESS: Serial connection working with v2 protocol")
    return True


class _EnrollEndpoint:
    """Bundles the fleet enroll server and its mDNS advertisement so run_fleet
    can start/stop both together."""

    def __init__(self, server, advertiser):
        self.server = server
        self.advertiser = advertiser

    async def stop(self) -> None:
        if self.advertiser is not None:
            await self.advertiser.stop()
        await self.server.stop()


async def _start_enroll_endpoint(fleet_config, fleet=None) -> "_EnrollEndpoint | None":
    """Start the fleet enrollment control endpoint + advertise it via mDNS.

    When a `fleet` is given, the endpoint also accepts encrypted device-PSK
    provisioning (Phase 5.2), applied via ``fleet.apply_provision``.
    Returns None when enrollment is disabled in config."""
    cfg = getattr(fleet_config, "enroll", None)
    if cfg is None or not cfg.enabled:
        return None

    import uuid
    from pathlib import Path

    from libltp.discovery import ServiceAdvertiser
    from libltp.identity import Identity
    from libltp.types import SERVICE_TYPE_FLEET
    from ltp_serial_sink.enrollment import FleetEnrollServer, FleetTrustStore

    identity = Identity.load_or_create(
        path=Path(cfg.identity_path) if cfg.identity_path else None
    )
    trust = FleetTrustStore(
        path=Path(cfg.trust_path) if cfg.trust_path else None
    )
    trust.load()
    server = FleetEnrollServer(
        identity,
        trust,
        port=cfg.port,
        apply_fn=fleet.apply_provision if fleet is not None else None,
    )
    await server.start()

    # Stable UUID derived from the identity so the advert survives restarts.
    fleet_uuid = uuid.uuid5(uuid.NAMESPACE_OID, identity.public_key.hex())
    advertiser = ServiceAdvertiser(
        service_type=SERVICE_TYPE_FLEET,
        name=f"ltp-fleet-{socket.gethostname()}",
        port=server.bound_port,
        device_id=fleet_uuid,
        display_name=f"Fleet @ {socket.gethostname()}",
        properties={
            "fleet_pub": identity.public_key.hex(),
            "fpr": identity.fingerprint,
            "enrolled": "1" if trust.is_enrolled else "0",
        },
    )
    try:
        await advertiser.start()
    except Exception as exc:  # noqa: BLE001 - advert is best-effort
        logging.getLogger(__name__).warning(f"Fleet mDNS advert failed: {exc}")
        advertiser = None

    # Let the server refresh the advert's enrolled flag when a controller pins it.
    server.advertiser = advertiser

    print(f"  Enroll endpoint: :{server.bound_port} "
          f"(fingerprint {identity.fingerprint}, "
          f"{'enrolled' if trust.is_enrolled else 'un-enrolled'})")
    return _EnrollEndpoint(server, advertiser)


async def run_fleet(fleet_config) -> None:
    """Run fleet mode until SIGINT/SIGTERM.

    Uses loop.add_signal_handler (not signal.signal): a plain signal handler
    only queues the Event wakeup, and PEP 475 resumes the interrupted
    epoll_wait without draining the ready queue — the loop would sleep until
    its next timer. run_sink tolerates that because it polls every 100ms;
    the fleet has no such heartbeat."""
    from ltp_serial_sink.enrollment import FleetProvisionStore
    from ltp_serial_sink.fleet import SerialFleet

    # Shared between the fleet (reads keys at adopt) and the control endpoint
    # (writes pushed keys), so Phase 5.2 provisioning is applied and persisted.
    provision_store = FleetProvisionStore()
    provision_store.load()
    fleet = SerialFleet(fleet_config, provision_store=provision_store)
    enroll_endpoint = await _start_enroll_endpoint(fleet_config, fleet)
    shutdown_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def request_shutdown(sig_name: str) -> None:
        logging.getLogger(__name__).info(f"Received {sig_name}, initiating shutdown...")
        shutdown_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, request_shutdown, sig.name)

    try:
        fleet_task = asyncio.create_task(fleet.run())
        shutdown_task = asyncio.create_task(shutdown_event.wait())
        done, pending = await asyncio.wait(
            [fleet_task, shutdown_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
    finally:
        await fleet.stop()
        if enroll_endpoint is not None:
            await enroll_endpoint.stop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)


async def run_sink(config: SerialSinkConfig) -> None:
    """Run the sink with robust signal handling."""
    sink = SerialSink(config)
    shutdown_event = asyncio.Event()

    def signal_handler(signum: int, frame: object) -> None:
        """Handle termination signals by triggering graceful shutdown."""
        sig_name = signal.Signals(signum).name
        logging.getLogger(__name__).info(f"Received {sig_name}, initiating shutdown...")
        shutdown_event.set()

    # Install signal handlers for graceful shutdown
    original_sigterm = signal.signal(signal.SIGTERM, signal_handler)
    original_sigint = signal.signal(signal.SIGINT, signal_handler)

    try:
        # Run sink until shutdown is requested
        sink_task = asyncio.create_task(sink.run())
        shutdown_task = asyncio.create_task(shutdown_event.wait())

        # Wait for either sink to finish or shutdown signal
        done, pending = await asyncio.wait(
            [sink_task, shutdown_task],
            return_when=asyncio.FIRST_COMPLETED,
        )

        # Cancel any pending tasks
        for task in pending:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    except Exception as e:
        logging.getLogger(__name__).error(f"Unexpected error: {e}")
    finally:
        # Always run cleanup, regardless of how we exited
        logging.getLogger(__name__).info("Running cleanup...")
        await sink.stop()
        logging.getLogger(__name__).info("Cleanup complete")

        # Restore original signal handlers
        signal.signal(signal.SIGTERM, original_sigterm)
        signal.signal(signal.SIGINT, original_sigint)


def _handle_enroll_command(args: argparse.Namespace) -> int:
    """Handle --enroll-status / --enroll-reset (fleet-side, no server running)."""
    from libltp.identity import Identity
    from ltp_serial_sink.enrollment import FleetTrustStore

    identity = Identity.load_or_create()
    trust = FleetTrustStore()
    trust.load()

    if args.enroll_reset:
        trust.reset()
        print("Enrollment reset — this fleet will pin the next controller to enroll.")
        return 0

    print(f"Fleet identity fingerprint: {identity.fingerprint}")
    print(f"Identity file: {identity.path}")
    if trust.is_enrolled:
        assert trust.controller_pub is not None
        print(f"Enrolled to controller: {trust.controller_pub.hex()}")
        print(f"Trust file: {trust.path}")
        print("Run with --enroll-reset to allow a different controller.")
    else:
        print("Not enrolled — no controller pinned yet.")
    return 0


def main() -> int:
    """Main entry point."""
    args = parse_args()

    # Set up logging
    log_level_str = "debug" if args.verbose else args.log_level
    log_level = getattr(logging, log_level_str.upper())
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    # Handle special commands
    if args.list_ports:
        list_ports()
        return 0

    if args.enroll_status or args.enroll_reset:
        return _handle_enroll_command(args)

    # Fleet mode: --fleet flag, or a config file with fleet/devices keys.
    raw_config: dict = {}
    if args.config:
        if not args.config.exists():
            print(f"Error: Config file not found: {args.config}", file=sys.stderr)
            return 1
        try:
            raw_config = load_yaml_config(args.config)
        except Exception as e:
            print(f"Error: {args.config}: {e}", file=sys.stderr)
            return 1

    if args.fleet or "fleet" in raw_config or "devices" in raw_config:
        from ltp_serial_sink.fleet import load_fleet_config

        try:
            fleet_config = load_fleet_config(raw_config)
        except Exception as e:
            # As for a single sink below: the file is the user's, and what
            # is wrong with it is said in one line, not as a traceback.
            print(f"Error: {args.config}: {e}", file=sys.stderr)
            return 1
        scan = fleet_config.scan
        print("Starting LTP Serial Sink fleet")
        print(f"  Scanning: {', '.join(scan.include)}")
        if scan.usb_ids:
            print(f"  USB filter: {', '.join(scan.usb_ids)}")
        print(f"  Probe timeout: {scan.probe_timeout}s")
        if scan.rescan_interval > 0:
            print(f"  Rescan interval: {scan.rescan_interval}s (hotplug enabled)")
        else:
            print("  Rescan: disabled (single scan at startup)")
        if fleet_config.devices:
            print(f"  Device overrides: {len(fleet_config.devices)}")
        print()
        asyncio.run(run_fleet(fleet_config))
        print("Shutdown complete")
        return 0

    # Load configuration
    if args.config:
        try:
            config = load_config(args.config)
        except Exception as e:
            print(f"Error: {args.config}: {e}", file=sys.stderr)
            return 1
        # Apply command-line overrides on top of the file.
        overrides = {}
        if args.debug:
            overrides["debug"] = True
        if args.no_serial:
            overrides["no_serial"] = True
        if overrides:
            config = SerialSinkConfig(**{**config.model_dump(), **overrides})
    else:
        config = config_from_args(args)

    # Validate port is specified (unless no-serial mode)
    if not config.port and not config.no_serial:
        print("Error: Serial port required. Use --port or specify in config file.", file=sys.stderr)
        print("Use --list-ports to see available ports.", file=sys.stderr)
        print("Use --no-serial to run without serial device.", file=sys.stderr)
        return 1

    # Test mode
    if args.test:
        if config.no_serial:
            print("Error: --test requires a serial port", file=sys.stderr)
            return 1
        return 0 if test_connection(config) else 1

    # Print startup info
    print(f"Starting LTP Serial Sink: {config.name}")
    if config.no_serial:
        print(f"  Mode: NO SERIAL (network test only)")
        print(f"  Pixels: {config.pixels if config.pixels > 0 else 60}")
    else:
        print(f"  Protocol: v2 (binary)")
        print(f"  Pixels: {config.pixels if config.pixels > 0 else 'auto-detect'}")
        print(f"  Serial port: {config.port}")
        print(f"  Baud rate: {config.baudrate}")
    if config.dimensions:
        print(f"  Dimensions: {config.dimensions}")
    print(f"  Debug packets: {config.debug}")
    print()

    # Run
    asyncio.run(run_sink(config))
    print("Shutdown complete")

    return 0


if __name__ == "__main__":
    sys.exit(main())
