"""What the host is playing, as live audio for the visualizers (Linux).

Every audio output has a "monitor" that can be recorded like a microphone.
PortAudio (sounddevice) does not list the monitors, so this input runs the
sound server's own recording tool and reads raw samples from it:

- parec (package pulseaudio-utils) talks to PulseAudio and to PipeWire.
- pw-record (pipewire-bin) talks to PipeWire only. It is second because a
  host can run PipeWire for video alone and leave the sound to PulseAudio.

The tool converts to the sample rate asked for. Under PipeWire the recording
follows the default output when that changes; silence comes as zeros.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from typing import IO, TYPE_CHECKING, Any

import numpy as np

from ltp_media_source.inputs.base import FitMode, MediaInput

if TYPE_CHECKING:
    from ltp_media_source.shared_context import SharedMediaContext

logger = logging.getLogger(__name__)

# How much audio the tool may hold back before passing it on.
LATENCY_MS = 20
# How long open() waits for the first samples, or for the tool to give up.
START_TIMEOUT_S = 2.0
# The tool ends when the sound server does (a log-out, an update): start it
# again this long after.
RESTART_DELAY_S = 2.0
# With no samples for this long the visualizers are given silence; they would
# otherwise go on showing the last sound.
SILENCE_AFTER_S = 0.25
# Audio kept while nobody reads it (the source is paused).
MAX_BACKLOG_S = 1.0

SAMPLE_BYTES = 4  # float32


def _parec_command(device: str | None, rate: int, channels: int) -> list[str]:
    source = "@DEFAULT_MONITOR@" if device is None else device
    if device is not None and not device.endswith(".monitor"):
        source += ".monitor"
    return ["parec", f"--device={source}", "--raw", "--format=float32le",
            f"--rate={rate}", f"--channels={channels}", f"--latency-msec={LATENCY_MS}",
            "--client-name=LTP system audio"]


def _pw_record_command(device: str | None, rate: int, channels: int) -> list[str]:
    command = ["pw-record", "--raw", "--format=f32", f"--rate={rate}",
               f"--channels={channels}", f"--latency={LATENCY_MS}ms",
               "--properties", "{ stream.capture.sink=true }"]
    if device is not None:
        command.append(f"--target={device.removesuffix('.monitor')}")
    return [*command, "-"]


def _pw_record_usable() -> bool:
    """Older versions cannot write raw samples."""
    if shutil.which("pw-record") is None:
        return False
    try:
        result = subprocess.run(["pw-record", "--help"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "--raw" in result.stdout + result.stderr


class SystemAudioInput(MediaInput):
    """Live audio from what the host is playing.

    Runs in the session that plays the sound: the sound server belongs to the
    logged-in user, and another account's service cannot reach it.
    """

    input_type = "system_audio"

    def __init__(
        self,
        device: str | None = None,
        sample_rate: int = 44100,
        channels: int = 2,
        frame_rate: float = 60.0,
        **kwargs: Any,
    ):
        """device: the name of an output, as `pactl list short sinks` shows
        it; None for the default output."""
        super().__init__(path=None, fit_mode=FitMode.CONTAIN, loop=False, speed=1.0, **kwargs)
        self._device = device
        self._sample_rate = sample_rate
        self._channels = channels
        self._frame_rate = frame_rate

        self._shared_context: SharedMediaContext | None = None
        self._command: list[str] = []
        self._process: subprocess.Popen[bytes] | None = None
        self._errors: IO[bytes] | None = None  # what the tool writes to stderr
        self._thread: threading.Thread | None = None
        self._closing = threading.Event()
        self._got_data = threading.Event()
        self._lock = threading.Lock()  # for _blocks and _process
        self._blocks: deque[np.ndarray] = deque()
        self._last_data = 0.0
        self._opened_at = 0.0

    @property
    def has_audio(self) -> bool:
        return True

    @property
    def frame_rate(self) -> float:
        """How often samples are passed on."""
        return self._frame_rate

    @property
    def duration(self) -> float | None:
        return None

    @property
    def native_dimensions(self) -> tuple[int, int]:
        return (0, 0)

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    def set_shared_context(self, context: SharedMediaContext) -> None:
        self._shared_context = context

    # --- the recording tool ---------------------------------------------------

    def _commands(self) -> list[list[str]]:
        args = (self._device, self._sample_rate, self._channels)
        commands = []
        if shutil.which("parec"):
            commands.append(_parec_command(*args))
        if _pw_record_usable():
            commands.append(_pw_record_command(*args))
        return commands

    def _start(self, command: list[str]) -> None:
        errors = tempfile.TemporaryFile()
        try:
            process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors,
                env={**os.environ, "LC_ALL": "C"},  # _error_text() is searched
            )
        except BaseException:
            errors.close()
            raise
        with self._lock:
            if self._errors is not None:
                self._errors.close()
            self._process, self._errors = process, errors

    def _error_text(self) -> str:
        if self._errors is None:
            return ""
        self._errors.seek(0)
        return self._errors.read()[-500:].decode(errors="replace").strip()

    def _stop_process(self) -> None:
        with self._lock:
            process = self._process
        if process is None:
            return
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    def _read_process(self) -> None:
        """Take samples from the tool until it ends."""
        with self._lock:
            process = self._process
        assert process is not None and process.stdout is not None
        frame_bytes = SAMPLE_BYTES * self._channels
        max_blocks_samples = int(MAX_BACKLOG_S * self._sample_rate)
        rest = b""
        with process.stdout as pipe:
            while data := pipe.read1(65536):
                data = rest + data
                whole = len(data) - len(data) % frame_bytes
                rest = data[whole:]
                if not whole:
                    continue
                block = np.frombuffer(data[:whole], dtype="<f4").reshape(-1, self._channels)
                with self._lock:
                    self._blocks.append(block)
                    while sum(map(len, self._blocks)) > max_blocks_samples and len(self._blocks) > 1:
                        self._blocks.popleft()
                    self._last_data = time.monotonic()
                self._got_data.set()

    def _run(self) -> None:
        """Reader thread: read, and start the tool again when it ends."""
        warned = False
        while True:
            self._got_data.clear()
            self._read_process()
            if self._got_data.is_set():
                warned = False
            self._stop_process()
            if self._closing.is_set():
                return
            # One message when it stops, not one for every try after.
            logger.log(
                logging.DEBUG if warned else logging.WARNING,
                f"System audio stopped ({self._error_text() or 'no reason given'}); trying again",
            )
            warned = True
            if self._closing.wait(RESTART_DELAY_S):
                return
            try:
                self._start(self._command)
            except OSError as e:
                logger.error(f"System audio: cannot start {self._command[0]}: {e}")
                return
            if self._closing.is_set():  # close() came during the start
                self._stop_process()
                return

    # --- MediaInput -----------------------------------------------------------

    def open(self) -> None:
        if self._opened:
            return
        commands = self._commands()
        if not commands:
            raise RuntimeError(
                "Capturing system audio needs parec (package pulseaudio-utils) or a "
                "pw-record that can write raw samples (package pipewire-bin)"
            )

        reasons = []
        for command in commands:
            self._start(command)
            self._command = command
            self._closing.clear()
            self._got_data.clear()
            # Watch for the first samples without taking them: a thread that
            # has started keeps reading, so it is started only once.
            if self._came_up():
                break
            self._stop_process()
            reason = self._error_text() or "it ended at once"
            reasons.append(f"{command[0]}: {reason}")
            if self._device is not None and "No such entity" in reason:
                raise RuntimeError(
                    f"No audio output named {self._device!r} (see: pactl list short sinks)"
                )
        else:
            raise RuntimeError(
                "Cannot capture system audio. It has to run as the user whose session plays "
                f"the sound. {'; '.join(reasons)}"
            )

        self._opened_at = self._last_data = time.monotonic()
        self._opened = True
        self._thread = threading.Thread(target=self._run, name="system-audio", daemon=True)
        self._thread.start()
        logger.info(
            f"Capturing system audio with {self._command[0]}: "
            f"{self._device or 'default output'} ({self._sample_rate}Hz, {self._channels}ch)"
        )

    def _came_up(self) -> bool:
        """Whether the tool just started records. One that is still running
        after the wait counts too, with a warning."""
        import select

        assert self._process is not None and self._process.stdout is not None
        # Readable: samples, or the end of a tool that gave up.
        ready, _, _ = select.select([self._process.stdout], [], [], START_TIMEOUT_S)
        if ready:
            return bool(self._process.stdout.peek(1))  # type: ignore[attr-defined]
        if self._process.poll() is not None:
            return False
        logger.warning(
            f"No audio from {self._command[0]} yet"
            + (f": is there an output named {self._device!r}?" if self._device else "")
        )
        return True

    def read_frame(self) -> np.ndarray | None:
        """Pass the samples since the last call to the shared context. There
        is no video frame to return."""
        if not self._opened:
            return None
        now = time.monotonic()
        with self._lock:
            blocks = list(self._blocks)
            self._blocks.clear()
            silent = now - self._last_data > SILENCE_AFTER_S
        if blocks:
            samples = np.concatenate(blocks)
        elif silent:
            samples = np.zeros(
                (int(self._sample_rate / self._frame_rate), self._channels), dtype=np.float32
            )
        else:
            samples = None
        if samples is not None and self._shared_context is not None:
            self._shared_context.write_audio_samples(samples)
        self._position = now - self._opened_at
        return None

    def close(self) -> None:
        self._closing.set()
        self._stop_process()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
        with self._lock:
            self._blocks.clear()
            if self._errors is not None:
                self._errors.close()
                self._errors = None
            self._process = None
        self._opened = False


def create_system_audio_input(device: str | int | None = None, **kwargs: Any) -> MediaInput:
    """The input for system audio on this platform.

    Elsewhere than on Linux the system offers no such recording by itself: a
    virtual device has to (BlackHole on macOS, "Stereo Mix" or a virtual cable
    on Windows), which is then an input like a microphone.
    """
    if sys.platform.startswith("linux"):
        return SystemAudioInput(device=None if device is None else str(device), **kwargs)
    if device is None:
        raise RuntimeError(
            "System audio on this platform needs the name of a loopback device, "
            "such as BlackHole (macOS) or Stereo Mix (Windows)"
        )
    from ltp_media_source.inputs.microphone import MicrophoneInput

    return MicrophoneInput(device=device, **kwargs)
