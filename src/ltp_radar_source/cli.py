"""Command-line interface for the LTP radar source (HLK-LD2410C over BLE)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import re
import signal
import sys

from ltp_radar_source import ld2410
from ltp_radar_source.ble_link import DEFAULT_NAME_PREFIX, RadarLink, scan
from ltp_radar_source.source import DEFAULT_MAX_RANGE_M, MODES, create_radar_source

logger = logging.getLogger(__name__)


def _dimensions(text: str) -> list[int]:
    """'60' -> [60] (strip); '16x16' -> [16, 16] (width x height)."""
    m = re.fullmatch(r"(\d+)(?:x(\d+))?", text.strip().lower())
    if not m:
        raise argparse.ArgumentTypeError("use N for a strip or WxH for a matrix")
    dims = [int(g) for g in m.groups() if g]
    if any(d < 1 for d in dims):
        raise argparse.ArgumentTypeError("dimensions must be positive")
    return dims


def _password(text: str) -> str:
    try:
        ld2410.password_command(text)
    except (ValueError, UnicodeEncodeError) as e:
        raise argparse.ArgumentTypeError(str(e))
    return text


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="ltp-radar-source",
        description="LTP source drawing an HLK-LD2410C presence radar, read over Bluetooth LE",
    )
    parser.add_argument("--name", "-n", default="LD2410C Radar", help="Source name")
    parser.add_argument(
        "--address", "-a", help="Radar's Bluetooth address (default: first radar found by name)"
    )
    parser.add_argument(
        "--name-prefix",
        default=DEFAULT_NAME_PREFIX,
        help=f"Advertised name to look for when no address is given (default: {DEFAULT_NAME_PREFIX})",
    )
    parser.add_argument(
        "--password",
        type=_password,
        default=ld2410.DEFAULT_PASSWORD,
        help="Radar's 6-character Bluetooth password (default: the factory one)",
    )
    parser.add_argument(
        "--dimensions",
        "-d",
        type=_dimensions,
        default=[60],
        help="Output size: N for a strip, WxH for a matrix (default: 60)",
    )
    parser.add_argument("--rate", "-r", type=int, default=30, help="Frame rate in Hz (default: 30)")
    parser.add_argument("--mode", "-m", choices=MODES, default="distance", help="What to draw")
    parser.add_argument(
        "--max-range",
        type=float,
        default=DEFAULT_MAX_RANGE_M,
        help=f"Metres at the far end of the output in distance mode (default: {DEFAULT_MAX_RANGE_M})",
    )
    parser.add_argument("--reverse", action="store_true", help="Near end at the last pixel")
    parser.add_argument("--sink", "-s", help="Connect to a sink (host:port)")
    parser.add_argument("--control-port", type=int, default=0, help="Control port (default: auto)")
    parser.add_argument(
        "--scan", action="store_true", help="List nearby LD2410 radars and exit"
    )
    parser.add_argument(
        "--monitor",
        action="store_true",
        help="Connect to the radar and print its reports; no LTP source",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Debug logging")
    return parser.parse_args(argv)


async def run_scan(args: argparse.Namespace) -> int:
    print(f"Scanning 10 s for Bluetooth devices named {args.name_prefix}* ...")
    try:
        found = await scan(name_prefix=args.name_prefix)
    except Exception as e:
        print(f"Bluetooth not available: {type(e).__name__}: {e}", file=sys.stderr)
        print("Is there an adapter, and is bluetoothd running?", file=sys.stderr)
        return 1
    if not found:
        print("No radar found. Is it powered, and not connected to a phone?")
        return 1
    for address, name, rssi in found:
        print(f"  {address}  {name}  RSSI {rssi} dBm")
    return 0


def format_report(r: ld2410.RadarReport) -> str:
    line = (
        f"{r.state_name:13s} moving {r.moving_distance_cm:4d} cm e{r.moving_energy:3d}  "
        f"static {r.static_distance_cm:4d} cm e{r.static_energy:3d}  "
        f"detect {r.detection_distance_cm:4d} cm"
    )
    if r.engineering:
        line += "  gates mov " + " ".join(f"{e:3d}" for e in r.moving_gate_energy)
        line += " | sta " + " ".join(f"{e:3d}" for e in r.static_gate_energy)
    return line


def format_params(p: ld2410.RadarParams) -> str:
    return (
        f"thresholds    mov {' '.join(f'{t:3d}' for t in p.moving_threshold)} (to gate {p.max_moving_gate})"
        f" | sta {' '.join(f'{t:3d}' for t in p.static_threshold)} (to gate {p.max_static_gate})"
        f"  no-one {p.no_one_duration_s} s"
    )


async def run_monitor(args: argparse.Namespace) -> int:
    def show(report: ld2410.RadarReport) -> None:
        print(format_report(report), flush=True)

    def show_params(p: ld2410.RadarParams) -> None:
        print(format_params(p), flush=True)

    link = RadarLink(
        show,
        on_params=show_params,
        address=args.address,
        name_prefix=args.name_prefix,
        password=args.password,
    )
    link.start()
    try:
        while True:
            await asyncio.sleep(1.0)
    finally:
        link.stop()
        s = link.stats
        print(f"\n{s.reports} reports, {s.connects} connections, {s.bad_frames} bad frames")
    return 0


async def run_source(args: argparse.Namespace) -> int:
    source = create_radar_source(
        name=args.name,
        dimensions=args.dimensions,
        rate=args.rate,
        address=args.address,
        name_prefix=args.name_prefix,
        password=args.password,
        mode=args.mode,
        max_range_m=args.max_range,
        reverse=args.reverse,
        control_port=args.control_port,
    )
    pattern = source._pattern  # the RadarPattern, which owns the BLE link
    await source.start()

    if args.sink:
        try:
            host, port = args.sink.rsplit(":", 1)
            await source.connect_to_sink(host, int(port))
        except ValueError:
            print(f"Invalid sink address: {args.sink}", file=sys.stderr)
        except Exception as e:
            print(f"Failed to connect to sink: {e}", file=sys.stderr)

    last_state = None
    try:
        while source.is_running:
            await asyncio.sleep(0.5)
            link = getattr(pattern, "link", None)
            if link is not None and link.stats.state != last_state:
                last_state = link.stats.state
                detail = link.stats.device or ""
                if last_state == "backoff":
                    detail = f"{link.stats.backoff_s:g} s after {link.stats.last_error or '?'}"
                logger.info(f"Radar link: {last_state} {detail}".rstrip())
    finally:
        await source.stop()
        if pattern is not None and hasattr(pattern, "close"):
            pattern.close()
    return 0


async def _until_terminated(coro) -> int:
    """Run a command; on SIGTERM cancel it so its cleanup runs, and exit 0.

    systemd stops the service with SIGTERM. Without this Python dies at
    once, the BLE link is never closed, and BlueZ keeps the radar connected
    with no-one reading it: a connected radar stops advertising, so the next
    start never finds it (seen on 3pi 2026-12-09 after `systemctl restart`).
    Ctrl-C (SIGINT) already takes the cancel path through asyncio.run.
    """
    task = asyncio.ensure_future(coro)
    terminated = False

    def on_term() -> None:
        nonlocal terminated
        terminated = True
        logger.info("SIGTERM: closing the radar link")
        task.cancel()

    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, on_term)
    try:
        return await task
    except asyncio.CancelledError:
        if terminated:
            return 0
        raise
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    if args.verbose:
        # bleak's own debug output is a flood; keep it at INFO.
        logging.getLogger("bleak").setLevel(logging.INFO)

    try:
        import bleak  # noqa: F401
    except ImportError:
        print("This source needs bleak: pip install 'ltp[radar]'", file=sys.stderr)
        return 2

    if args.scan:
        runner = run_scan
    elif args.monitor:
        runner = run_monitor
    else:
        runner = run_source
        dims = "x".join(str(d) for d in args.dimensions)
        print(f"Starting LTP Radar Source: {args.name}")
        print(f"  Radar: {args.address or args.name_prefix + '*'}")
        print(f"  Output: {dims} at {args.rate} Hz, mode {args.mode}")
        print()

    try:
        return asyncio.run(_until_terminated(runner(args)))
    except KeyboardInterrupt:
        print("\nShutdown requested")
        return 0


if __name__ == "__main__":
    sys.exit(main())
