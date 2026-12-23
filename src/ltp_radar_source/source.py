"""LD2410C radar source: a Pattern that draws radar reports, and its Source.

Three ways to draw what the radar sees (the "mode" control):

  presence  the whole output glows: moving colour while something moves,
            static colour while something is present but still, fading
            out over `fade` seconds when the room empties.
  distance  the output is a range scale, near end at pixel 0 (unless
            `reverse`): a blob of the moving colour at the moving target's
            distance and one of the static colour at the static target's,
            each as bright as the radar's energy for it.
  gates     one segment per distance gate (9 at the radar's default), lit
            by how far that gate's moving energy is above the radar's own
            threshold for it (moving colour), plus the same for its static
            energy (static colour): an empty room is dark, as the radar sees
            it. Needs engineering mode, which the link turns on, and the
            thresholds, which the link reads; without them raw energies are
            drawn. On a matrix the gates are columns and the level is bar
            height.

A strip gets the line as is; a matrix repeats it on every row (presence,
distance) or draws bars (gates).

Whatever the mode, the source also reports inputs the controller's rules can
fire on (sent only when they change):

  0 presence  true while the radar reports any target (its own decision,
              so it holds for the radar's no-one duration, 5 s by default)
  1 moving    true while it reports a moving target
  2 still     true while it reports a still target
  3 zone      "none", "near", "middle" or "far": where the target is, by
              the radar's detection distance against the near_m and far_m
              controls, with 15 cm of hysteresis at each boundary
  4 distance  the detection distance in cm (0 with nobody there), sent at
              most twice a second and only on a 10 cm change

Reports older than STALE_S count as nobody there for the inputs too.
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from collections.abc import Callable
from typing import Any

import numpy as np

from ltp_radar_source import ld2410
from ltp_radar_source.ble_link import DEFAULT_NAME_PREFIX, RadarLink
from ltp_source.patterns.base import Pattern, PatternRegistry
from ltp_source.source import Source, SourceConfig, stable_device_id

logger = logging.getLogger(__name__)

MODES = ("presence", "distance", "gates")

# The radar's farthest gate at its default 0.75 m gate size: 8 x 0.75 m.
DEFAULT_MAX_RANGE_M = 6.0
DEFAULT_MOVING_COLOR = "#FF5000"  # warm: something moving
DEFAULT_STATIC_COLOR = "#0050FF"  # cool: someone there but still
# Seconds for a light to fade out once the radar stops seeing its target.
DEFAULT_FADE_S = 1.0
# Seconds for a light to come up: quick, so a person walking in is seen at once.
RISE_S = 0.15
# Time constant smoothing blob positions, so 10 Hz reports glide.
POSITION_SMOOTH_S = 0.2
# Blob half-width as a fraction of the range scale (one gate at 6 m).
BLOB_HALF_WIDTH = 0.0625
# A blob's brightness never goes below this while its target is seen, so a
# weak echo (energy 5) still shows where the target is.
MIN_BLOB_LEVEL = 0.25
# Reports older than this are ignored: the link is down or the radar silent.
STALE_S = 2.0

# --- Inputs for controller rules ---------------------------------------------
INPUT_PRESENCE, INPUT_MOVING, INPUT_STILL, INPUT_ZONE, INPUT_DISTANCE = range(5)
ZONES = ("none", "near", "middle", "far")
DEFAULT_NEAR_M = 1.0  # nearer than this: "near"
DEFAULT_FAR_M = 3.0  # this far or farther: "far"
# A zone is kept until the distance is this far past its boundary, so a
# person standing on a boundary does not flip the zone with every report
# (the radar's distance wanders by about 10 cm when nothing moves).
ZONE_HYSTERESIS_M = 0.15
# The distance input is a reading for display and logs, not a trigger: it
# is sent only on a change this big, and at most this often.
DISTANCE_STEP_CM = 10
DISTANCE_MIN_INTERVAL_S = 0.5


def _hex_rgb(color: str) -> np.ndarray:
    c = color.lstrip("#")
    return np.array([int(c[i : i + 2], 16) for i in (0, 2, 4)], dtype=np.float32)


def _ramp(current: float, target: float, dt: float, rise: float, fall: float) -> float:
    """Move a 0..1 level linearly toward target: full scale in `rise` seconds
    going up, in `fall` seconds going down. Linear, not exponential, so a
    held target reaches full brightness and a lost one reaches black."""
    span = rise if target > current else fall
    if span <= 0:
        return target
    step = dt / span
    if target > current:
        return min(target, current + step)
    return max(target, current - step)


def _glide(current: float, target: float, dt: float, tau: float) -> float:
    """Move a position exponentially toward target (time constant tau)."""
    return current + (target - current) * (1.0 - np.exp(-dt / tau))


@PatternRegistry.register
class RadarPattern(Pattern):
    """Draws HLK-LD2410C reports received over Bluetooth LE."""

    name = "ld2410"
    description = "HLK-LD2410C 24 GHz presence radar over Bluetooth"

    def __init__(self, params: dict[str, Any] | None = None):
        super().__init__(params)
        p = params or {}
        self._mode: str = p.get("mode", "distance")
        if self._mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        self._max_range_m: float = float(p.get("max_range_m", DEFAULT_MAX_RANGE_M))
        self._moving_color: str = p.get("moving_color", DEFAULT_MOVING_COLOR).upper()
        self._static_color: str = p.get("static_color", DEFAULT_STATIC_COLOR).upper()
        self._fade_s: float = float(p.get("fade", DEFAULT_FADE_S))
        self._reverse: bool = bool(p.get("reverse", False))
        self._near_m: float = float(p.get("near_m", DEFAULT_NEAR_M))
        self._far_m: float = float(p.get("far_m", DEFAULT_FAR_M))

        # Input state; on_report (BLE thread) and render (source loop) both
        # update it, so it has its own lock.
        self._input_lock = threading.Lock()
        self._set_input: Callable[[int, Any], None] | None = None
        self._inputs_live = False  # True while inputs reflect a fresh report
        self._zone = "none"
        self._distance_sent = 0
        self._distance_sent_at = 0.0

        self._lock = threading.Lock()
        self._report: ld2410.RadarReport | None = None
        self._report_time = 0.0  # time.monotonic() of the last report
        self._thresholds: tuple[np.ndarray, np.ndarray] | None = None

        # Smoothed drawing state, advanced in render().
        self._last_render: float | None = None
        self._moving_level = 0.0
        self._static_level = 0.0
        self._moving_pos: float | None = None  # metres
        self._static_pos: float | None = None

        self._link: RadarLink | None = None
        if p.get("connect", True):
            self._link = RadarLink(
                self.on_report,
                on_params=self.on_params,
                address=p.get("address"),
                name_prefix=p.get("name_prefix", DEFAULT_NAME_PREFIX),
                password=p.get("password", ld2410.DEFAULT_PASSWORD),
            )
            self._link.start()

    # --- input --------------------------------------------------------------

    def on_report(self, report: ld2410.RadarReport) -> None:
        """Called from the BLE thread for every report."""
        now = time.monotonic()
        with self._lock:
            self._report = report
            self._report_time = now
        self._update_inputs(report, now)

    def on_params(self, params: ld2410.RadarParams) -> None:
        """Called from the BLE thread with the radar's gate thresholds."""
        mov, sta = params.effective_thresholds()
        with self._lock:
            self._thresholds = (np.array(mov, np.float32), np.array(sta, np.float32))

    @property
    def link(self) -> RadarLink | None:
        return self._link

    def _current(self, now: float) -> ld2410.RadarReport | None:
        with self._lock:
            if self._report is None or now - self._report_time > STALE_S:
                return None
            return self._report

    # --- inputs ---------------------------------------------------------------

    def get_inputs(self) -> list[dict[str, Any]]:
        return [
            {"name": "presence", "type": "motion", "value": False},
            {"name": "moving", "type": "motion", "value": False},
            {"name": "still", "type": "motion", "value": False},
            {"name": "zone", "type": "zone", "value": "none"},
            {"name": "distance", "type": "analog", "value": 0},
        ]

    def attach_inputs(self, set_input: Callable[[int, Any], None]) -> None:
        self._set_input = set_input

    def _update_inputs(self, report: ld2410.RadarReport | None, now: float) -> None:
        set_input = self._set_input
        with self._input_lock:
            self._inputs_live = report is not None
            moving = report is not None and report.moving
            still = report is not None and report.static
            present = moving or still
            distance_cm = report.detection_distance_cm if present else 0
            self._zone = self._zone_for(distance_cm / 100.0) if present else "none"

            send_distance = (
                distance_cm == 0
                or self._distance_sent == 0
                or (
                    abs(distance_cm - self._distance_sent) >= DISTANCE_STEP_CM
                    and now - self._distance_sent_at >= DISTANCE_MIN_INTERVAL_S
                )
            )
            if send_distance and distance_cm != self._distance_sent:
                self._distance_sent = distance_cm
                self._distance_sent_at = now
            zone, distance = self._zone, self._distance_sent

        if set_input is None:
            return
        set_input(INPUT_PRESENCE, present)
        set_input(INPUT_MOVING, moving)
        set_input(INPUT_STILL, still)
        set_input(INPUT_ZONE, zone)
        set_input(INPUT_DISTANCE, distance)

    def _zone_for(self, metres: float) -> str:
        """The zone for a distance, keeping the current zone near its edges."""
        bounds = {
            "near": (float("-inf"), self._near_m),
            "middle": (self._near_m, self._far_m),
            "far": (self._far_m, float("inf")),
        }
        if self._zone in bounds:
            lo, hi = bounds[self._zone]
            if lo - ZONE_HYSTERESIS_M <= metres < hi + ZONE_HYSTERESIS_M:
                return self._zone
        for zone, (lo, hi) in bounds.items():
            if lo <= metres < hi:
                return zone
        return "far"  # near_m >= far_m leaves no middle; past both is far

    # --- drawing --------------------------------------------------------------

    def render(self, buffer: np.ndarray) -> None:
        now = time.monotonic()
        dt = 0.0 if self._last_render is None else max(0.0, now - self._last_render)
        self._last_render = now
        report = self._current(now)
        if report is None and self._inputs_live:
            self._update_inputs(None, now)  # the radar went quiet: nobody there
        self._advance(report, dt)

        if buffer.ndim == 3:
            height, width = buffer.shape[0], buffer.shape[1]
        else:
            height, width = 1, buffer.shape[0]

        if self._mode == "gates" and buffer.ndim == 3:
            img = self._gate_bars(report, width, height)
        else:
            line = self._line(report, width)
            img = np.broadcast_to(line, (height, width, 3)) if buffer.ndim == 3 else line

        if self._reverse:
            img = img[..., ::-1, :]
        buffer[:] = np.clip(img, 0, 255).astype(np.uint8)

    def _advance(self, report: ld2410.RadarReport | None, dt: float) -> None:
        moving = report is not None and report.moving
        static = report is not None and report.static
        self._moving_level = _ramp(self._moving_level, float(moving), dt, RISE_S, self._fade_s)
        self._static_level = _ramp(self._static_level, float(static), dt, RISE_S, self._fade_s)
        if moving:
            self._moving_pos = self._glide(self._moving_pos, report.moving_distance_cm / 100.0, dt)
        if static:
            self._static_pos = self._glide(self._static_pos, report.static_distance_cm / 100.0, dt)

    @staticmethod
    def _glide(pos: float | None, target: float, dt: float) -> float:
        if pos is None:
            return target  # first sighting: appear where it is, no sweep
        return _glide(pos, target, dt, POSITION_SMOOTH_S)

    def _line(self, report: ld2410.RadarReport | None, width: int) -> np.ndarray:
        mov_rgb, sta_rgb = _hex_rgb(self._moving_color), _hex_rgb(self._static_color)
        line = np.zeros((width, 3), dtype=np.float32)

        if self._mode == "presence":
            line[:] = mov_rgb * self._moving_level + sta_rgb * self._static_level

        elif self._mode == "distance":
            x = (np.arange(width, dtype=np.float32) + 0.5) / width  # pixel centres, 0..1
            for pos, level, energy, rgb in (
                (self._static_pos, self._static_level, self._energy(report, "static"), sta_rgb),
                (self._moving_pos, self._moving_level, self._energy(report, "moving"), mov_rgb),
            ):
                if pos is None or level <= 0.001:
                    continue
                centre = min(pos / self._max_range_m, 1.0)
                # Never narrower than one pixel, or a short strip drops it.
                half = max(BLOB_HALF_WIDTH, 0.75 / width)
                shape = np.clip(1.0 - np.abs(x - centre) / half, 0.0, 1.0)
                brightness = level * max(MIN_BLOB_LEVEL, energy)
                line += shape[:, None] * rgb * brightness

        else:  # gates
            mov_e, sta_e = self._gate_energies(report)
            if mov_e.size:
                gate_of_pixel = (np.arange(width) * mov_e.size) // width
                line = (
                    mov_e[gate_of_pixel, None] * mov_rgb + sta_e[gate_of_pixel, None] * sta_rgb
                )
        return line

    def _gate_bars(self, report: ld2410.RadarReport | None, width: int, height: int) -> np.ndarray:
        img = np.zeros((height, width, 3), dtype=np.float32)
        mov_e, sta_e = self._gate_energies(report)
        if not mov_e.size:
            return img
        mov_rgb, sta_rgb = _hex_rgb(self._moving_color), _hex_rgb(self._static_color)
        gate_of_col = (np.arange(width) * mov_e.size) // width
        # Rows counted from the bottom: row height-1 is the floor of the bar.
        from_bottom = (height - 1 - np.arange(height))[:, None] + 0.5
        mov_lit = from_bottom < mov_e[gate_of_col][None, :] * height
        sta_lit = from_bottom < sta_e[gate_of_col][None, :] * height
        img += mov_lit[..., None] * mov_rgb
        img += sta_lit[..., None] * sta_rgb
        return img

    @staticmethod
    def _energy(report: ld2410.RadarReport | None, which: str) -> float:
        if report is None:
            return 0.0
        e = report.moving_energy if which == "moving" else report.static_energy
        return min(e, 100) / 100.0

    def _gate_energies(self, report: ld2410.RadarReport | None) -> tuple[np.ndarray, np.ndarray]:
        """Per-gate levels 0..1: energy above the radar's threshold, scaled so
        the threshold is 0 and energy 100 is 1. Raw energy/100 until the
        thresholds have been read."""
        if report is None or not report.engineering:
            return np.zeros(0, np.float32), np.zeros(0, np.float32)
        n = max(len(report.moving_gate_energy), len(report.static_gate_energy))
        mov = np.zeros(n, np.float32)
        sta = np.zeros(n, np.float32)
        mov[: len(report.moving_gate_energy)] = report.moving_gate_energy
        sta[: len(report.static_gate_energy)] = report.static_gate_energy
        with self._lock:
            thresholds = self._thresholds
        if thresholds is None:
            return np.minimum(mov, 100) / 100.0, np.minimum(sta, 100) / 100.0
        return self._above(mov, thresholds[0]), self._above(sta, thresholds[1])

    @staticmethod
    def _above(energy: np.ndarray, threshold: np.ndarray) -> np.ndarray:
        t = np.full(energy.shape, float(ld2410.UNUSED_GATE_THRESHOLD), np.float32)
        k = min(len(t), len(threshold))
        t[:k] = threshold[:k]  # a gate with no threshold read is not drawn
        # Lit only above the threshold: 0 at it, 1 at energy 100. Strictly
        # above, because the radar sets the static threshold of gates 0 and 1
        # to 0 (they are not used for static targets) and their energy is 0.
        span = np.maximum(100.0 - t, 1.0)
        return np.clip((np.minimum(energy, 100) - t) / span, 0.0, 1.0)

    # --- controls -------------------------------------------------------------

    def get_controls(self) -> list[dict[str, Any]]:
        return [
            {
                "id": "mode",
                "name": "Mode",
                "description": "What to draw: overall presence, target distance, or gate energies",
                "type": "enum",
                "value": self._mode,
                "options": [
                    {"value": "presence", "label": "Presence", "description": "Whole output glows"},
                    {"value": "distance", "label": "Distance", "description": "Targets on a range scale"},
                    {"value": "gates", "label": "Gates", "description": "Energy per distance gate"},
                ],
                "group": "pattern",
            },
            {
                "id": "max_range_m",
                "name": "Max Range",
                "description": "Distance at the far end of the output (distance mode)",
                "type": "number",
                "value": self._max_range_m,
                "min": 0.5,
                "max": 8.0,
                "step": 0.25,
                "unit": "m",
                "group": "pattern",
            },
            {
                "id": "moving_color",
                "name": "Moving Colour",
                "description": "Colour for a moving target",
                "type": "color",
                "value": self._moving_color,
                "group": "pattern",
            },
            {
                "id": "static_color",
                "name": "Static Colour",
                "description": "Colour for a present but still target",
                "type": "color",
                "value": self._static_color,
                "group": "pattern",
            },
            {
                "id": "fade",
                "name": "Fade",
                "description": "Seconds to fade out after a target is lost",
                "type": "number",
                "value": self._fade_s,
                "min": 0.0,
                "max": 30.0,
                "step": 0.1,
                "unit": "s",
                "group": "pattern",
            },
            {
                "id": "reverse",
                "name": "Reverse",
                "description": "Put the near end at the last pixel",
                "type": "boolean",
                "value": self._reverse,
                "group": "pattern",
            },
            {
                "id": "near_m",
                "name": "Near Zone",
                "description": "Zone input: nearer than this is \"near\"",
                "type": "number",
                "value": self._near_m,
                "min": 0.25,
                "max": 8.0,
                "step": 0.25,
                "unit": "m",
                "group": "inputs",
            },
            {
                "id": "far_m",
                "name": "Far Zone",
                "description": "Zone input: this far or farther is \"far\"",
                "type": "number",
                "value": self._far_m,
                "min": 0.25,
                "max": 8.0,
                "step": 0.25,
                "unit": "m",
                "group": "inputs",
            },
        ]

    def set_param(self, name: str, value: Any) -> None:
        if name == "mode" and value in MODES:
            self._mode = value
        elif name == "max_range_m":
            self._max_range_m = max(0.5, float(value))
        elif name == "moving_color":
            self._moving_color = str(value).upper()
        elif name == "static_color":
            self._static_color = str(value).upper()
        elif name == "fade":
            self._fade_s = max(0.0, float(value))
        elif name == "reverse":
            self._reverse = bool(value)
        elif name == "near_m":
            self._near_m = float(value)
        elif name == "far_m":
            self._far_m = float(value)

    def close(self) -> None:
        if self._link is not None:
            self._link.stop()
            self._link = None


def create_radar_source(
    name: str = "LD2410C Radar",
    dimensions: list[int] | None = None,
    rate: int = 30,
    address: str | None = None,
    name_prefix: str = DEFAULT_NAME_PREFIX,
    password: str = ld2410.DEFAULT_PASSWORD,
    mode: str = "distance",
    max_range_m: float = DEFAULT_MAX_RANGE_M,
    reverse: bool = False,
    control_port: int = 0,
    connect: bool = True,
) -> Source:
    """A standard ltp_source.Source drawing an LD2410C with the 'ld2410' pattern."""
    # A pinned radar is known by its own address, whatever host reads it. One
    # found by name is not known until it is connected: host and source name.
    key = f"ld2410:{address.lower()}" if address else f"ld2410:{socket.gethostname()}:{name}"
    config = SourceConfig(
        device_id=stable_device_id(key),
        name=name,
        description="HLK-LD2410C 24 GHz presence radar (Bluetooth)",
        dimensions=dimensions or [60],
        rate=rate,
        pattern="ld2410",
        pattern_params={
            "address": address,
            "name_prefix": name_prefix,
            "password": password,
            "mode": mode,
            "max_range_m": max_range_m,
            "reverse": reverse,
            "connect": connect,
        },
        control_port=control_port,
    )
    return Source(config)
