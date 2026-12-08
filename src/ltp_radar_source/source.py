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
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

import numpy as np

from ltp_radar_source import ld2410
from ltp_radar_source.ble_link import DEFAULT_NAME_PREFIX, RadarLink
from ltp_source.patterns.base import Pattern, PatternRegistry
from ltp_source.source import Source, SourceConfig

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
        with self._lock:
            self._report = report
            self._report_time = time.monotonic()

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

    # --- drawing --------------------------------------------------------------

    def render(self, buffer: np.ndarray) -> None:
        now = time.monotonic()
        dt = 0.0 if self._last_render is None else max(0.0, now - self._last_render)
        self._last_render = now
        report = self._current(now)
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
    config = SourceConfig(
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
