"""Run the ltp_tof_source sketch on the host.

tof_source_host_harness.cpp compiles the real sketch - control channel,
controls, picture, sensor handling, console, settings storage - against
stand-ins for the board: WiFi is loopback sockets, the flash settings store is
a file, and the VL53L5CX is made up by the harness, which ranges whatever
scene a test sets and can be told to go wrong in the ways a real one does.

A Board is one power-up. Its control channel is a real TCP port and its frames
are real UDP packets, so the tests talk to it with libltp, the code the
controller uses.

The firmware's clock is the harness's, not the host's: it moves only when the
firmware waits, and real time is paced to it (`speed` times as fast). How long
something took is therefore asked of the board (now(), sleep()), never
measured with the host's clock.
"""

import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SKETCH = ROOT / "arduino" / "ltp_tof_source"
HERE = Path(__file__).parent
HARNESS_SRC = HERE / "tof_source_host_harness.cpp"
STUBS = HERE / "tof_host"

# What the harness wraps each of its own lines in, among the console's text.
LOG_OPENS, LOG_CLOSES = b"\x1e", b"\x1f\n"

# How the harness ends, apart from being told to quit (the harness's own
# EXIT_WATCHDOG and EXIT_RESTART).
EXIT_WATCHDOG = 3
EXIT_RESTART = 4

# The firmware's time runs this much faster than real time unless a test says
# otherwise: the sensor's 15 frames a second arrive 75 a second.
DEFAULT_SPEED = 5


def arduinojson_src():
    """ArduinoJson's sources, or None: the sketch's one library that is not stood in for."""
    candidates = [os.environ.get("ARDUINOJSON_SRC"),
                  Path.home() / "Arduino" / "libraries" / "ArduinoJson" / "src"]
    for candidate in candidates:
        if candidate and (Path(candidate) / "ArduinoJson.h").is_file():
            return Path(candidate)
    return None


def missing():
    """Why the sketch cannot be built here, or None."""
    if shutil.which("g++") is None:
        return "g++ not installed"
    if arduinojson_src() is None:
        return "ArduinoJson not installed (make -C arduino/ltp_tof_source install-libs)"
    return None


def build(directory, four_wire=False):
    """Compile the sketch for the host. Sanitizers abort on a bad access or overflow.

    four_wire: the build for a sensor wired without INT and LPn.
    """
    exe = Path(directory) / "tof_source_host_harness"
    flags = ["-DTOF_INT_PIN=-1", "-DTOF_LPN_PIN=-1"] if four_wire else []
    subprocess.run(
        ["g++", "-std=gnu++17", "-O1", "-Wall", "-Wextra", "-Werror", "-Wno-unused-function",
         # ArduinoJson's iterator, under the sanitizers: a false alarm of GCC's.
         "-Wno-maybe-uninitialized",
         "-fsanitize=undefined,address", "-fno-sanitize-recover=undefined",
         *flags,
         f"-I{STUBS}", f"-I{SKETCH}", "-isystem", str(arduinojson_src()),
         str(HARNESS_SRC), "-o", str(exe)],
        check=True,
    )
    return exe


class Board:
    """One power-up of the firmware.

    log      what the harness reported: one entry per "HOST: ..." line
    console  everything the firmware printed on its USB serial port

    Both come off one stream, in the order they happened, and reading either
    first waits until everything the firmware has done so far has been read:
    "this was logged" and "this was not printed" mean what they say, whatever
    else (a reply on the network, say) the test saw first.
    """

    def __init__(self, exe, nvs, start=None, reset_reason=None, clock_start=None,
                 speed=DEFAULT_SPEED, tcp_port=None):
        """tcp_port: the control channel's port, for a board that restarts and
        must be found where it was; otherwise any free one."""
        commands = [f"speed {speed}"] + ([start] if start else [])
        env = dict(os.environ, TOF_HOST_NVS=str(nvs), TOF_HOST_START=";".join(commands))
        env.pop("TOF_HOST_TCP_PORT", None)
        if tcp_port is not None:
            env["TOF_HOST_TCP_PORT"] = str(tcp_port)
        if reset_reason:
            env["TOF_HOST_RESET_REASON"] = reset_reason
        if clock_start is not None:
            env["TOF_HOST_CLOCK_START"] = str(clock_start)
        self.speed = speed
        self.stray = []         # stderr: sanitizer reports
        self._log = []
        self._console = ""
        self._synced = 0        # the last !sync the harness has acknowledged
        self._syncs = 0
        self._changed = threading.Condition()
        self._process = subprocess.Popen(
            [str(exe)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env
        )
        self._reader = threading.Thread(target=self._read_output, daemon=True)
        self._stray_reader = threading.Thread(target=self._read_stray, daemon=True)
        self._reader.start()
        self._stray_reader.start()

    # -- what the firmware and the harness say --------------------------------

    def _read_output(self):
        """Split the stream into console text and the harness's lines."""
        pending = b""
        while True:
            chunk = self._process.stdout.read1(4096)
            if not chunk:
                break
            pending += chunk
            with self._changed:
                while pending:
                    opens = pending.find(LOG_OPENS)
                    if opens < 0:
                        self._console += pending.decode(errors="replace")
                        pending = b""
                        break
                    self._console += pending[:opens].decode(errors="replace")
                    closes = pending.find(LOG_CLOSES, opens)
                    if closes < 0:
                        pending = pending[opens:]       # the rest of the line is still to come
                        break
                    line = pending[opens + 1:closes].decode(errors="replace")
                    pending = pending[closes + len(LOG_CLOSES):]
                    line = line.removeprefix("HOST: ")
                    if line.startswith("ok sync "):
                        self._synced = int(line[len("ok sync "):])
                    else:
                        self._log.append(line)
                self._changed.notify_all()

    def _read_stray(self):
        for raw in self._process.stderr:
            with self._changed:
                self.stray.append(raw.decode(errors="replace").rstrip("\n"))
                self._changed.notify_all()

    def _report(self):
        return ("\n--- log ---\n" + "\n".join(self._log[-40:])
                + "\n--- console ---\n" + self._console[-2000:]
                + ("\n--- stderr ---\n" + "\n".join(self.stray[-40:]) if self.stray else ""))

    def _wait(self, find, what, timeout):
        deadline = time.monotonic() + timeout
        with self._changed:
            while True:
                found = find()
                if found is not None:
                    return found
                left = deadline - time.monotonic()
                if left <= 0 or not self._reader.is_alive():
                    raise AssertionError(f"never saw {what}" + self._report())
                self._changed.wait(min(left, 0.2))

    def _settle(self):
        """Wait until everything the firmware has done so far has been read."""
        if self._process.poll() is not None:
            self._reader.join(5.0)
            return
        self._syncs += 1
        number = self._syncs
        try:
            self._write(f"!sync {number}")
        except (BrokenPipeError, OSError):
            self._reader.join(5.0)      # it ended meanwhile: all it said is being read
            return
        deadline = time.monotonic() + 5.0
        with self._changed:
            while self._synced < number:
                if not self._reader.is_alive():
                    return
                if time.monotonic() > deadline:
                    raise AssertionError("the firmware's loop has stopped coming round" + self._report())
                self._changed.wait(0.2)

    @property
    def log(self):
        self._settle()
        return self._log

    @property
    def console(self):
        self._settle()
        return self._console

    def wait_log(self, pattern, since=0, timeout=5.0):
        """The first log line from `since` on that matches; returns the match."""
        regex = re.compile(pattern)

        def find():
            for line in self._log[since:]:
                match = regex.search(line)
                if match:
                    return match
            return None

        return self._wait(find, f"log line /{pattern}/", timeout)

    def wait_console(self, pattern, since=0, timeout=5.0):
        """Console output from `since` on that matches; returns the match."""
        regex = re.compile(pattern)
        return self._wait(lambda: regex.search(self._console, since), f"console /{pattern}/", timeout)

    def logged(self, pattern, since=0):
        """The log lines from `since` on that match."""
        regex = re.compile(pattern)
        return [line for line in self.log[since:] if regex.search(line)]

    # -- what a test does to it ------------------------------------------------

    def _write(self, line):
        self._process.stdin.write(line.encode() + b"\n")
        self._process.stdin.flush()

    def command(self, text, timeout=5.0):
        """A harness command (see the harness source). Returns what it logged."""
        since = len(self._log)
        self._write("!" + text)
        self.wait_log(rf"^ok {re.escape(text)}$", since, timeout)
        return self._log[since:]

    def type(self, text, until=None, timeout=5.0):
        """Type a line at the USB console. With `until`, wait for output that
        matches it and return what was printed up to the end of that line."""
        since = len(self.console)
        self._write(text)
        if until is None:
            return None
        self.wait_console(until + r"[^\n]*\n", since, timeout)
        return self._console[since:]

    def _answer(self, text, pattern):
        """What a harness command answered: the line of its own among whatever
        else was logged while it was carried out. Returns the match."""
        lines = self.command(text)
        for line in lines:
            match = re.match(pattern, line)
            if match:
                return match
        raise AssertionError(f"!{text} was not answered with /{pattern}/: {lines}" + self._report())

    def now(self):
        """The firmware's clock, in ms. It does not wrap as millis() does."""
        return int(self._answer("now", r"now (\d+)$").group(1))

    def sleep(self, ms):
        """Let this much of the firmware's time pass."""
        until = self.now() + ms
        while True:
            left = until - self.now()
            if left <= 0:
                return
            time.sleep(max(left / 1000.0 / self.speed, 0.001))

    # -- shorthand -------------------------------------------------------------

    @property
    def port(self):
        """The control channel's TCP port, once the firmware is on the network."""
        return int(self.wait_log(r"^listening (\d+)$").group(1))

    def wait_ranging(self, since=0, timeout=5.0):
        return self.wait_log(r"^sensor start \d+ zones \d+ Hz$", since, timeout)

    def led(self):
        """(level, changes so far, the firmware's clock in ms) of the status LED pin."""
        match = self._answer("led", r"led level=(-?\d+) changes=(\d+) at=(\d+)$")
        return int(match.group(1)), int(match.group(2)), int(match.group(3))

    def led_blinks(self, ms):
        """(level at the end, changes of level per second) over this much of
        the firmware's time."""
        _, changes, at = self.led()
        self.sleep(ms)
        level, changes_after, at_after = self.led()
        return level, (changes_after - changes) * 1000.0 / (at_after - at)

    def driver_objects(self):
        """How many objects the sensor library has allocated and not freed."""
        return int(self._answer("allocs", r"allocs (-?\d+)$").group(1))

    # -- the end ---------------------------------------------------------------

    def wait_exit(self, timeout=5.0):
        """Wait for the firmware to restart or be reset; returns the exit code."""
        try:
            return self._process.wait(timeout)
        except subprocess.TimeoutExpired:
            raise AssertionError("the firmware is still running" + self._report()) from None

    def close(self):
        """Stop it. Fails if a sanitizer found anything while it ran."""
        if self._process.poll() is None:
            self._process.kill()
        self._process.wait()
        self._reader.join(2.0)
        self._stray_reader.join(2.0)
        for pipe in (self._process.stdin, self._process.stdout, self._process.stderr):
            try:
                pipe.close()
            except OSError:
                pass
        assert not self.stray, "the firmware wrote to stderr:\n" + "\n".join(self.stray[:60])
