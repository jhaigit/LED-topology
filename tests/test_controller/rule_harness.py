"""Stand-ins for driving the rule engine in tests: no devices, no waiting.

FakeInputManager is the part of InputEventManager the engine uses.
ManualClock is time that moves only when a test says so: a monotonic clock,
a wall clock and timers. make_engine builds a RuleEngine on both, with the
router, controller and sink controller replaced by recording mocks.
"""

import asyncio
import heapq
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from ltp_controller.rule_engine import RuleEngine

DEVICE = "dev-1"  # the device most tests put their inputs on


class FakeInputManager:
    """Listeners and last values, as the rule engine sees InputEventManager."""

    def __init__(self) -> None:
        self._listeners: list[Callable[..., None]] = []
        self._load_listeners: list[Callable[..., None]] = []
        self._connection_listeners: list[Callable[..., None]] = []
        self._values: dict[tuple[str, int], Any] = {}
        self._down: set[str] = set()  # devices whose inputs cannot be heard

    def add_load_listener(self, callback: Callable[..., None]) -> None:
        if callback not in self._load_listeners:
            self._load_listeners.append(callback)

    def remove_load_listener(self, callback: Callable[..., None]) -> None:
        if callback in self._load_listeners:
            self._load_listeners.remove(callback)

    def add_connection_listener(self, callback: Callable[..., None]) -> None:
        if callback not in self._connection_listeners:
            self._connection_listeners.append(callback)

    def remove_connection_listener(self, callback: Callable[..., None]) -> None:
        if callback in self._connection_listeners:
            self._connection_listeners.remove(callback)

    def is_connected(self, device_id: str) -> bool:
        return device_id not in self._down

    def disconnect(self, device_id: str, tell: bool = True) -> None:
        """The device's inputs cease to be heard. tell=False: nobody is told,
        as for a device that was never there or a drop not yet noticed."""
        self._down.add(device_id)
        if tell:
            for listener in list(self._connection_listeners):
                listener(device_id, False)

    def reconnect(self, device_id: str, values: dict[int, Any] | None = None) -> None:
        """The device is back: the values read on the new connection are
        loaded first, then the connection is reported, as the real manager
        does it."""
        self._down.discard(device_id)
        for input_id, value in (values or {}).items():
            self.load(device_id, input_id, value)
        for listener in list(self._connection_listeners):
            listener(device_id, True)

    def get_input_state(self, device_id: str, input_id: int) -> Any:
        """The input's state (an object with .value), None if never heard."""
        if (device_id, input_id) not in self._values:
            return None
        return SimpleNamespace(value=self._values[(device_id, input_id)])

    def load(self, device_id: str, input_id: int, value: Any) -> None:
        """A device's capability reply gives an input's value: stored, and
        told to the load listeners; not an input event."""
        self._values[(device_id, input_id)] = value
        for listener in list(self._load_listeners):
            listener(device_id, input_id, value)

    def know(self, device_id: str, input_id: int, value: Any) -> None:
        """The value is on record and nobody is told: as when a rule is
        created after its device connected."""
        self._values[(device_id, input_id)] = value

    def add_listener(self, callback: Callable[..., None]) -> None:
        if callback not in self._listeners:
            self._listeners.append(callback)

    def remove_listener(self, callback: Callable[..., None]) -> None:
        if callback in self._listeners:
            self._listeners.remove(callback)

    def emit(
        self,
        device_id: str,
        input_id: int,
        old: Any,
        new: Any,
        name: str = "in",
        input_type: str = "button",
    ) -> None:
        """One input event exactly as given: this old value, this new one."""
        self._values[(device_id, input_id)] = new
        for listener in list(self._listeners):
            listener(device_id, input_id, name, input_type, old, new)

    def set(self, device_id: str, input_id: int, value: Any, **kw: Any) -> None:
        """An input takes a value, as an INPUT_EVENT reports it: the old value
        is the one last heard, None if there was none. Like the real manager
        it tells listeners every time, changed or not."""
        self.emit(device_id, input_id, self._values.get((device_id, input_id)), value, **kw)


class _Timer:
    """What ManualClock.call_later returns: the part of asyncio.TimerHandle
    the engine uses."""

    def __init__(self, when: float, callback: Callable[..., None], args: tuple) -> None:
        self.when = when
        self._callback = callback
        self._args = args
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def cancelled(self) -> bool:
        return self._cancelled


class ManualClock:
    """Monotonic time, wall-clock time and timers, all moved by advance().

    The wall clock starts at `wall` ("YYYY-MM-DD HH:MM:SS", local time) and
    the monotonic clock at an arbitrary value; advance() moves both by the
    same amount and runs the timers that fall due, each at its own time.
    """

    MONOTONIC_START_S = 1000.0  # arbitrary; not zero, so "never" (0) differs

    def __init__(self, wall: str = "2026-12-10 18:00:10") -> None:
        self._mono = self.MONOTONIC_START_S
        self._wall = time.mktime(time.strptime(wall, "%Y-%m-%d %H:%M:%S"))
        self._timers: list[tuple[float, int, _Timer]] = []
        self._order = 0  # keeps timers due at the same time in creation order

    def time(self) -> float:
        """Monotonic seconds, as loop.time()."""
        return self._mono

    def localtime(self) -> time.struct_time:
        """Local wall-clock time, as time.localtime()."""
        return time.localtime(self._wall)

    def call_later(self, delay: float, callback: Callable[..., None], *args: Any) -> _Timer:
        """As loop.call_later: run callback(*args) once delay has passed."""
        timer = _Timer(self._mono + max(0.0, delay), callback, args)
        self._order += 1
        heapq.heappush(self._timers, (timer.when, self._order, timer))
        return timer

    def advance(self, seconds: float) -> None:
        """Move time forward, running due timers in order. A timer that sets
        another one within the span has that one run too."""
        end = self._mono + seconds
        while self._timers and self._timers[0][0] <= end:
            when, _, timer = heapq.heappop(self._timers)
            self._wall += when - self._mono
            self._mono = when
            if not timer.cancelled():
                timer._callback(*timer._args)
        self._wall += end - self._mono
        self._mono = end

    def set_wall(self, wall: str) -> None:
        """Step the wall clock alone, as a clock change or a new day does."""
        self._wall = time.mktime(time.strptime(wall, "%Y-%m-%d %H:%M:%S"))

    def pending(self) -> int:
        """Timers set and neither run nor cancelled."""
        return sum(1 for _, _, t in self._timers if not t.cancelled())


def make_engine(clock: ManualClock | None = None) -> tuple[RuleEngine, SimpleNamespace]:
    """A RuleEngine whose outside world is recorded, not real.

    Returns the engine and its parts: `inputs` (FakeInputManager), `clock`,
    `router`, `controller`, `sink_controller`, and `log`, the actions that
    reached the router in the order they ran, as ("enable_route", id) and
    ("disable_route", id).
    """
    clock = clock or ManualClock()
    log: list[tuple[str, str]] = []

    async def enable_route(route_id: str) -> bool:
        log.append(("enable_route", route_id))
        return True

    async def disable_route(route_id: str) -> bool:
        log.append(("disable_route", route_id))
        return True

    router = MagicMock()
    router.enable_route = AsyncMock(side_effect=enable_route)
    router.disable_route = AsyncMock(side_effect=disable_route)

    controller = MagicMock()
    controller.get_sink = MagicMock(return_value=None)
    controller.set_device_control = AsyncMock(return_value=True)

    sink_controller = MagicMock()
    for name in ("paint_pixels", "fill_solid", "clear"):
        setattr(sink_controller, name, AsyncMock(return_value={"status": "ok"}))

    inputs = FakeInputManager()
    engine = RuleEngine(
        controller,
        router,
        None,
        inputs,
        sink_controller=sink_controller,
        wall_clock=clock.localtime,
        timers=clock,
    )
    parts = SimpleNamespace(
        inputs=inputs,
        clock=clock,
        router=router,
        controller=controller,
        sink_controller=sink_controller,
        log=log,
    )
    return engine, parts


async def settle() -> None:
    """Let what the engine handed to the event loop run to the end."""
    # An action list is a coroutine handed over with run_coroutine_threadsafe:
    # one turn to make its task, then one per awaited mock inside it. Ten is
    # more than any list in these tests needs.
    for _ in range(10):
        await asyncio.sleep(0)


def state_of(engine: RuleEngine, rule: Any) -> str | None:
    """A level rule's state as the API shows it: off, waiting_on, on,
    waiting_off, or None while its condition is not known."""
    status = engine.rule_status(rule.id)
    assert status is not None
    return status["state"]


async def scheduler_pass(engine: RuleEngine) -> None:
    """One pass of the scheduler, now, instead of waiting for its tick."""
    await engine._scheduler_pass()
    await settle()


async def until(condition: Callable[[], Any], what: str, timeout: float = 5.0) -> None:
    """Wait for something that takes real time (the scheduler's own loop)."""
    try:
        async with asyncio.timeout(timeout):
            while not condition():
                await asyncio.sleep(0.005)
    except TimeoutError:
        raise AssertionError(f"never happened: {what}") from None
