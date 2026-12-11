"""Rule engine for evaluating triggers and executing actions."""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any

from ltp_controller.controller import Controller
from ltp_controller.input_manager import InputEventManager
from ltp_controller.router import RoutingEngine
from ltp_controller.rule_state import Effect, Event, Level, condition, edge_matches, step
from ltp_controller.rules import (
    DAY_NAMES,
    INPUT_TRIGGERS,
    Action,
    ActionType,
    Rule,
    TimeWindow,
    Trigger,
    TriggerType,
    day_key,
)
from ltp_controller.sink_control import SinkController
from ltp_controller.time_window import (
    SunFunction,
    format_wall,
    in_window,
    nearest_minute,
    sun_day,
    sun_moment_is,
    wall_minute,
)
from ltp_controller.virtual_sources import VirtualSourceManager

if TYPE_CHECKING:
    from ltp_controller.sequence import SequenceManager

logger = logging.getLogger(__name__)

SECONDS_PER_MINUTE = 60
# How many dates' sunrise and sunset the engine keeps: the three around
# today that each pass asks for, with room for a change of day.
SUN_DAYS_REMEMBERED = 16
# "Ask the input manager for the value", where None is itself a value.
_ASK: Any = object()


def _cron_field_matches(
    field_str: str, current: int, field_min: int = 0, is_dow: bool = False
) -> bool:
    """Check if a single cron field matches a value.

    Supports: * (any), N (exact), N,N (list), N-N (range), */N (step), N-N/N (range+step).

    field_min is the field's smallest legal value (0 for minute/hour/dow,
    1 for day-of-month/month); */N counts from it, so day-of-month */10 fires
    on the 1st/11th/21st/31st rather than the 10th/20th/30th. is_dow accepts 7
    as an alias for Sunday (tm_wday 6), and day names (mon..sun) in place of
    numbers.
    """

    def number(token: str) -> int:
        """A field value: a number, or in the day-of-week field a day name."""
        if is_dow:
            if day_key(token) in DAY_NAMES:
                return DAY_NAMES.index(day_key(token))
            return 6 if int(token) == 7 else int(token)
        return int(token)

    for part in field_str.split(","):
        step = 1
        if "/" in part:
            part, step_str = part.split("/", 1)
            step = int(step_str)

        if part == "*":
            if (current - field_min) % step == 0:
                return True
        elif "-" in part:
            lo_s, hi_s = part.split("-", 1)
            lo, hi = number(lo_s), number(hi_s)
            if lo <= current <= hi and (current - lo) % step == 0:
                return True
        else:
            if current == number(part):
                return True
    return False


class _Keep:
    """Stands for "leave this field as it is" in update_rule, where None
    already means "remove it" for a rule's time window."""


KEEP = _Keep()


@dataclass
class _RuleRuntime:
    """What the engine remembers about one rule while it runs.

    Written on the event loop only; the web threads read it for display.
    Thrown away and started afresh when the rule is edited, enabled or
    disabled, and never saved: after a restart a rule finds its state again
    from the first value it sees (rule_state.step).
    """

    state: Level | None = None  # level rules; None until the condition is known
    since: float | None = None  # wall-clock time of the last change of state
    latched: bool | None = None  # the input condition last time, for `release`
    timer: Any = None  # the pending for_s or hold_s timer
    timer_ends: float | None = None  # monotonic time at which it ends
    last_fired: float | None = None  # monotonic time an edge rule last fired
    actions_tail: asyncio.Future | None = None  # the action list queued last
    stale: bool = False  # its device has been unreachable for stale_s
    stale_timer: Any = None  # ends when the device will have been, if it stays so
    told_unknown: bool = False  # "condition unknown" has been logged
    problem: str | None = None  # why validate() refuses the rule, if it does


class RuleEngine:
    """Evaluates rules against input events and the time, and executes
    their actions.

    Edge rules (input_change) fire when an input event matches. Level rules
    (input_state, time_window) are on or off: the engine keeps their state
    and their timers, runs `actions` when one turns on and `exit_actions`
    when it turns off (rule_state.py has the logic). Schedule rules fire at
    a moment. A scheduler pass every SCHEDULE_TICK_S seconds looks at the
    moments and at every rule with a time window.

    Threads: input events, timers, the scheduler and every action run on
    the event loop, and so does everything that touches a rule's runtime.
    Rules are created, edited and deleted from web request threads; what
    such a change means for the runtime is done on the loop, in
    _rule_changed, never on the web thread.
    """

    # Seconds between scheduler passes. Schedule triggers have minute
    # resolution, so two passes per minute cannot miss one; a time window
    # opens and closes within this long of its bound.
    SCHEDULE_TICK_S = 30.0
    # A pass that runs late (a stalled loop, a suspended host) looks back
    # over the minutes it missed, this far at most. Further back, a moment
    # is gone: firing "18:00" at 19:30 would surprise more than skipping it.
    SCHEDULE_CATCH_UP_MAX_S = 300.0
    # The wall clock shows the same time twice when the clocks go back, by
    # an hour (two, in a few places). A pass further behind a rule's last
    # firing than this is not that: someone set the clock back, and the
    # rule fires again.
    CLOCK_SET_BACK_MIN = 120

    def __init__(
        self,
        controller: Controller,
        router: RoutingEngine,
        virtual_source_manager: VirtualSourceManager | None,
        input_manager: InputEventManager,
        sink_controller: SinkController | None = None,
        sequence_manager: SequenceManager | None = None,
        wall_clock: Callable[[], time.struct_time] = time.localtime,
        timers: Any = None,
    ):
        self.controller = controller
        self.router = router
        self.virtual_source_manager = virtual_source_manager
        self.input_manager = input_manager
        self.sink_controller = sink_controller
        self.sequence_manager = sequence_manager
        # Local wall-clock time, for schedule moments and time windows; a
        # parameter so tests can say what time it is.
        self._wall_clock = wall_clock
        # Monotonic time and timers for for_s, hold_s and cooldown_s: an
        # object with time() and call_later(), as an event loop has. None
        # means the engine's event loop; a parameter for the same reason.
        self._timer_source = timers
        self._rules: dict[str, Rule] = {}
        self._runtime: dict[str, _RuleRuntime] = {}
        self._running = False
        self._event_loop: asyncio.AbstractEventLoop | None = None
        self._scheduler_task: asyncio.Task | None = None
        # Per schedule rule: the wall minute up to which it has fired.
        self._last_schedule_check: dict[str, int] = {}
        # Monotonic time since which a device's inputs cannot be heard, for
        # `stale_s` (see _device_gone). No entry: reachable, or not asked.
        self._unreachable_since: dict[str, float] = {}
        # The minute (since the epoch) of the scheduler's previous pass.
        self._last_pass_minute: int | None = None
        # In-flight jittered schedule fires (held so they aren't GC'd mid-sleep)
        self._jitter_tasks: set[asyncio.Task] = set()
        # Queued action lists of level rules, held for the same reason.
        self._action_tasks: set[asyncio.Task] = set()
        # (latitude, longitude) in degrees, for sunrise and sunset; None
        # until it is set, and rules that need the sun do nothing till then.
        self._location: tuple[float, float] | None = None
        self._sun: SunFunction | None = None
        controller.on_device_id_change(self._on_device_id_change)

    def _on_device_id_change(self, old_id: str, new_id: str) -> None:
        """Re-point input triggers and action targets at a device whose
        stable ID changed."""
        if old_id in self._unreachable_since:
            self._unreachable_since.setdefault(new_id, self._unreachable_since.pop(old_id))
        for rule in self._rules.values():
            if rule.trigger.sink_id == old_id:
                rule.trigger.sink_id = new_id
                logger.info(f"Rule {rule.name}: trigger sink {old_id} -> {new_id}")
            for action in (*rule.actions, *rule.exit_actions):
                if action.target_id == old_id:
                    action.target_id = new_id
                    logger.info(f"Rule {rule.name}: action target {old_id} -> {new_id}")

    def set_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Set the event loop for async action execution."""
        self._event_loop = loop

    def start(self) -> None:
        """Start the rule engine: listen for input events, start the
        scheduler, and bring every level rule to the state its condition
        has now."""
        self.input_manager.add_listener(self._on_input_event)
        self.input_manager.add_load_listener(self._on_input_loaded)
        self.input_manager.add_connection_listener(self._on_connection_change)
        self._running = True
        if self._event_loop and self._event_loop.is_running():
            self._scheduler_task = asyncio.run_coroutine_threadsafe(
                self._start_scheduler(), self._event_loop
            )
        self._post_to_loop(self._evaluate_all)
        logger.info(f"Rule engine started with {len(self._rules)} rules")

    async def _start_scheduler(self) -> None:
        """Create the scheduler task inside the event loop."""
        self._scheduler_task = asyncio.create_task(self._schedule_loop())

    def stop(self) -> None:
        """Stop the rule engine. Pending timers are cancelled and nothing
        more runs; what the rules switched stays as it is."""
        self._running = False
        self.input_manager.remove_listener(self._on_input_event)
        self.input_manager.remove_load_listener(self._on_input_loaded)
        self.input_manager.remove_connection_listener(self._on_connection_change)
        if self._scheduler_task and not self._scheduler_task.done():
            self._scheduler_task.cancel()
        self._scheduler_task = None
        for runtime in self._runtime.values():
            self._cancel_timers(runtime)
        self._runtime.clear()
        self._unreachable_since.clear()
        logger.info("Rule engine stopped")

    # ==================== Clocks and the sun ====================

    def _timers(self) -> Any:
        """Where monotonic time and timers come from (see __init__)."""
        return self._timer_source or self._event_loop

    def _monotonic(self) -> float:
        timers = self._timers()
        return timers.time() if timers is not None else time.monotonic()

    @property
    def location(self) -> tuple[float, float] | None:
        """(latitude, longitude) in degrees, or None if it is not set."""
        return self._location

    def set_location(self, location: tuple[float, float] | None) -> None:
        """Set or clear the place sunrise and sunset are computed for. Takes
        effect at once: rules that need the sun start (or stop) working."""
        if location is None:
            self._location, self._sun = None, None
        else:
            latitude, longitude = location
            self._location = (latitude, longitude)
            # A few dates around today are asked for again at every pass.
            self._sun = functools.lru_cache(maxsize=SUN_DAYS_REMEMBERED)(
                lambda day: sun_day(day, latitude, longitude)
            )
        self._post_to_loop(self._evaluate_all)

    def sun_today(self) -> dict[str, Any] | None:
        """Today's sunrise and sunset as local "HH:MM" for display, None for
        each on a day the sun does not rise or set; None with no location."""
        if self._sun is None:
            return None
        now = self._wall_clock()
        today = self._sun(date(now.tm_year, now.tm_mon, now.tm_mday))
        if today.polar is not None or today.sunrise is None or today.sunset is None:
            return {"sunrise": None, "sunset": None, "polar": today.polar}
        return {
            "sunrise": format_wall(nearest_minute(today.sunrise)),
            "sunset": format_wall(nearest_minute(today.sunset)),
            "polar": None,
        }

    def _window_state(self, window: TimeWindow) -> bool | None:
        """Is it inside the window now? None: cannot be said (no location)."""
        return in_window(window, self._wall_clock(), self._sun)

    # ==================== Rule changes, on the loop ====================

    def _post_to_loop(self, fn: Callable[..., None], *args: Any) -> None:
        """Run fn(*args) on the event loop.

        Called from web request threads and from the loop itself. With no
        loop running (rules loaded from the config before start, unit tests)
        nothing else can be using the engine, so fn runs here and now.
        """
        loop = self._event_loop
        if loop is None or not loop.is_running():
            fn(*args)
            return
        try:
            on_loop = asyncio.get_running_loop() is loop
        except RuntimeError:
            on_loop = False
        if on_loop:
            fn(*args)
        else:
            loop.call_soon_threadsafe(fn, *args)

    def _rule_changed(self, rule_id: str, deleted: bool = False) -> None:
        """Bring what the engine remembers about a rule in line with a
        change to it. Runs on the event loop (see _post_to_loop).

        The rule's runtime is thrown away, with its timers: a rule that was
        created, edited or enabled has no state, and its condition as it is
        now decides (rule_state.step); one that was disabled or deleted runs
        nothing more. An edited or re-enabled schedule rule keeps its
        "already fired this minute" mark, so an edit within the minute it
        fired does not fire it again.
        """
        old = self._runtime.pop(rule_id, None)
        if old is not None:
            self._cancel_timers(old)
        if deleted:
            self._last_schedule_check.pop(rule_id, None)
            return
        rule = self._rules.get(rule_id)
        if rule is None or not self._running:
            return
        runtime = self._runtime_for(rule)
        if old is not None:
            # Action lists queued before the change still run first.
            runtime.actions_tail = old.actions_tail
        self._evaluate_level(rule)

    @staticmethod
    def _problem_with(rule: Rule) -> str | None:
        """Why the rule cannot run, in validate()'s words; None if it can."""
        try:
            rule.validate()
        except ValueError as e:
            return str(e)
        return None

    def _runtime_for(self, rule: Rule) -> _RuleRuntime:
        """The rule's runtime, made (and the rule checked) on first use."""
        runtime = self._runtime.get(rule.id)
        if runtime is None:
            # A rule that does not validate (one written by hand in the
            # config; the API refuses them) is kept, shown with the reason,
            # and does nothing: a rule the engine dropped would vanish from
            # the file at the next save.
            runtime = _RuleRuntime(problem=self._problem_with(rule))
            if runtime.problem:
                logger.warning(f"Rule {rule.name} is not running: {runtime.problem}")
            self._runtime[rule.id] = runtime
        return runtime

    def _evaluate_all(self) -> None:
        """Evaluate every level rule as things stand now. On the loop."""
        if not self._running:
            return
        for rule in list(self._rules.values()):
            try:
                self._runtime_for(rule)
                self._evaluate_level(rule)
            except Exception as e:
                logger.error(f"Rule {rule.name}: evaluation failed: {e}")

    def rule_status(self, rule_id: str) -> dict[str, Any] | None:
        """How a rule stands now, for display; None for an unknown rule.

        Always: `problem` if the rule is refused, `needs_location` if it
        needs the sun and no location is set, `in_window` if it has a time
        window. For a level rule also `state` (off, waiting_on, on,
        waiting_off; None while its condition is unknown), `since` (when it
        got there) and `seconds_left` on a running timer. Read from a web
        thread without locking: each value is right, the set may be a step
        apart.
        """
        rule = self._rules.get(rule_id)
        if rule is None:
            return None
        runtime = self._runtime.get(rule_id)
        status: dict[str, Any] = {}
        problem = runtime.problem if runtime is not None else self._problem_with(rule)
        if problem:
            status["problem"] = problem
        if rule.needs_sun() and self._location is None:
            status["needs_location"] = True
        windows = rule.windows()
        if windows:
            status["in_window"] = self._window_state(windows[0])
        if rule.is_level:
            state = runtime.state if runtime is not None else None
            ends = runtime.timer_ends if runtime is not None else None
            status["state"] = state.value if state is not None else None
            status["since"] = runtime.since if runtime is not None else None
            status["seconds_left"] = (
                max(0.0, ends - self._monotonic()) if ends is not None else None
            )
            if runtime is not None and runtime.stale:
                status["unreachable"] = True
        return status

    # ==================== CRUD Operations ====================

    def create_rule(
        self,
        name: str,
        trigger: Trigger,
        actions: list[Action],
        enabled: bool = True,
        exit_actions: list[Action] | None = None,
        during: TimeWindow | None = None,
    ) -> Rule:
        """Create a new rule. Raises ValueError for one that cannot mean
        what it says (Rule.validate)."""
        rule = Rule.create(name, trigger, actions, enabled, exit_actions, during)
        rule.validate()
        self._rules[rule.id] = rule
        logger.info(f"Created rule: {rule.name} (ID: {rule.id})")
        self._post_to_loop(self._rule_changed, rule.id)
        return rule

    def get_rule(self, rule_id: str) -> Rule | None:
        """Get a rule by ID."""
        return self._rules.get(rule_id)

    def update_rule(
        self,
        rule_id: str,
        name: str | None = None,
        trigger: Trigger | None = None,
        actions: list[Action] | None = None,
        enabled: bool | None = None,
        exit_actions: list[Action] | None = None,
        during: TimeWindow | None | _Keep = KEEP,
    ) -> Rule | None:
        """Update an existing rule. None leaves a field as it is, except
        `during`, where None removes the window and KEEP leaves it. Raises
        ValueError, changing nothing, if the result would not validate."""
        rule = self._rules.get(rule_id)
        if not rule:
            return None

        changes: dict[str, Any] = {}
        if name is not None:
            changes["name"] = name
        if trigger is not None:
            changes["trigger"] = trigger
        if actions is not None:
            changes["actions"] = actions
        if enabled is not None:
            changes["enabled"] = enabled
        if exit_actions is not None:
            changes["exit_actions"] = exit_actions
        if not isinstance(during, _Keep):
            changes["during"] = during
        dataclasses.replace(rule, **changes).validate()
        for field_name, value in changes.items():
            setattr(rule, field_name, value)

        logger.info(f"Updated rule: {rule.name} (ID: {rule.id})")
        self._post_to_loop(self._rule_changed, rule.id)
        return rule

    def delete_rule(self, rule_id: str) -> bool:
        """Delete a rule."""
        rule = self._rules.pop(rule_id, None)
        if rule:
            logger.info(f"Deleted rule: {rule.name} (ID: {rule.id})")
            self._post_to_loop(self._rule_changed, rule.id, True)
            return True
        return False

    def enable_rule(self, rule_id: str) -> bool:
        """Enable a rule. Enabling one that is enabled changes nothing: it
        keeps its state and its timers."""
        rule = self._rules.get(rule_id)
        if rule:
            if not rule.enabled:
                rule.enabled = True
                logger.info(f"Enabled rule: {rule.name}")
                self._post_to_loop(self._rule_changed, rule.id)
            return True
        return False

    def disable_rule(self, rule_id: str) -> bool:
        """Disable a rule. Its timers are cancelled and nothing runs; what
        it switched stays as it is."""
        rule = self._rules.get(rule_id)
        if rule:
            if rule.enabled:
                rule.enabled = False
                logger.info(f"Disabled rule: {rule.name}")
                self._post_to_loop(self._rule_changed, rule.id)
            return True
        return False

    @property
    def rules(self) -> list[Rule]:
        """Get all rules."""
        return list(self._rules.values())

    # ==================== Persistence ====================

    def load_from_config(self, rules: list[dict[str, Any]]) -> None:
        """Load rules from configuration."""
        for rule_data in rules:
            try:
                rule = Rule.from_dict(rule_data)
                self._rules[rule.id] = rule
                logger.debug(f"Loaded rule: {rule.name}")
                self._post_to_loop(self._rule_changed, rule.id)
            except Exception as e:
                logger.error(f"Failed to load rule: {e}")

        logger.info(f"Loaded {len(self._rules)} rules from config")

    def to_config(self) -> list[dict[str, Any]]:
        """Export rules to configuration format."""
        return [rule.to_dict() for rule in self._rules.values()]

    # ==================== Event Handling ====================

    def _on_input_event(
        self,
        sink_id: str,
        input_id: int,
        name: str,
        input_type: str,
        old_value: Any,
        new_value: Any,
    ) -> None:
        """Handle an input event: every rule on that input looks at it."""
        # Snapshot the rules: this runs on the event loop (a device's control
        # connection calls its handler from its reader task) while web request
        # threads may create/delete rules, so iterating the live dict would
        # raise "dictionary changed size during iteration".
        for rule in list(self._rules.values()):
            trigger = rule.trigger
            if not rule.enabled or trigger.type not in INPUT_TRIGGERS:
                continue
            if trigger.sink_id != sink_id or trigger.input_id != input_id:
                continue
            try:
                if trigger.type == TriggerType.INPUT_STATE:
                    self._evaluate_level(rule, new_value)
                elif self._edge_fires(rule, old_value, new_value):
                    logger.info(f"Rule triggered: {rule.name} (sink={sink_id}, input={input_id})")
                    rule.last_triggered = time.time()
                    rule.trigger_count += 1
                    self._dispatch(rule, self._execute_actions(list(rule.actions)))
            except Exception as e:
                logger.error(f"Rule {rule.name}: evaluation failed: {e}")

    def _on_input_loaded(self, device_id: str, input_id: int, value: Any) -> None:
        """An input's value was read from its device's capability reply
        (first contact, or a reconnect). Level rules take it as the current
        value: it is how a rule gets its first one. Edge rules do not: a
        value that is merely read is not a change."""
        for rule in list(self._rules.values()):
            trigger = rule.trigger
            if not rule.enabled or trigger.type != TriggerType.INPUT_STATE:
                continue
            if trigger.sink_id != device_id or trigger.input_id != input_id:
                continue
            try:
                self._evaluate_level(rule, value)
            except Exception as e:
                logger.error(f"Rule {rule.name}: evaluation failed: {e}")

    def _on_connection_change(self, device_id: str, connected: bool) -> None:
        """A device's inputs started or ceased to be heard (see the input
        manager's add_connection_listener). Level rules with `stale_s` on
        that device are looked at again: the time since which the device is
        unreachable starts or ends here."""
        if connected:
            self._unreachable_since.pop(device_id, None)
        else:
            self._unreachable_since.setdefault(device_id, self._monotonic())
        for rule in list(self._rules.values()):
            trigger = rule.trigger
            if not rule.enabled or trigger.type != TriggerType.INPUT_STATE:
                continue
            if trigger.stale_s is None or trigger.sink_id != device_id:
                continue
            try:
                self._evaluate_level(rule)
            except Exception as e:
                logger.error(f"Rule {rule.name}: evaluation failed: {e}")

    def _dispatch(self, rule: Rule, coro: Any) -> None:
        """Hand an edge rule's action list to the event loop."""
        if self._event_loop and self._event_loop.is_running():
            asyncio.run_coroutine_threadsafe(coro, self._event_loop)
            return
        # Try to get the current event loop
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                asyncio.run_coroutine_threadsafe(coro, loop)
            else:
                loop.run_until_complete(coro)
        except RuntimeError:
            coro.close()
            logger.warning(f"No event loop available to execute rule: {rule.name}")

    # ==================== Edge rules ====================

    def _edge_fires(self, rule: Rule, old_value: Any, new_value: Any) -> bool:
        """Does this change of its input fire an input_change rule now?"""
        trigger = rule.trigger
        if not edge_matches(trigger, old_value, new_value):
            return False
        runtime = self._runtime_for(rule)
        if runtime.problem:
            return False
        # Outside its window a match is dropped; so is one whose window
        # cannot be told (a sun bound and no location).
        if rule.during is not None and not self._window_state(rule.during):
            return False
        if trigger.cooldown_s > 0:
            now = self._monotonic()
            if runtime.last_fired is not None and now - runtime.last_fired < trigger.cooldown_s:
                return False
            runtime.last_fired = now
        return True

    # ==================== Level rules ====================

    def _evaluate_level(self, rule: Rule, value: Any = _ASK) -> None:
        """Bring a level rule's state in line with its condition as it is
        now. `value` is its input's current value where the caller has it;
        otherwise the input manager is asked. On the loop."""
        if not self._running or not rule.is_level or not rule.enabled:
            return
        if self._rules.get(rule.id) is not rule:  # deleted since the caller looked
            return
        runtime = self._runtime_for(rule)
        if runtime.problem:
            return
        holds = self._condition(rule, runtime, value)
        if holds is None:
            # Unknown changes nothing: no step, no timer.
            if not runtime.told_unknown:
                runtime.told_unknown = True
                logger.info(f"Rule {rule.name}: its condition is not known yet")
            return
        runtime.told_unknown = False
        self._step(rule, runtime, Event.CONDITION_TRUE if holds else Event.CONDITION_FALSE)

    def _condition(self, rule: Rule, runtime: _RuleRuntime, value: Any) -> bool | None:
        """A level rule's condition now: true, false, or None for unknown."""
        trigger = rule.trigger
        if trigger.type == TriggerType.TIME_WINDOW:
            return self._window_state(trigger.window) if trigger.window is not None else None
        if trigger.stale_s is not None and self._device_gone(rule, runtime):
            # False whatever the input last said, and whatever the window
            # says; a band of `release` starts again from "off".
            runtime.latched = False
            return False
        if value is _ASK:
            known = self.input_manager.get_input_state(trigger.sink_id, trigger.input_id)
            value = known.value if known is not None else None
        holds = condition(trigger, value, runtime.latched)
        if holds is not None:
            # Remembered whatever the window says, so that the band of
            # `release` is right when the window opens.
            runtime.latched = holds
        if rule.during is not None:
            inside = self._window_state(rule.during)
            if inside is None:
                return None
            if not inside:
                return False  # whatever the input says
        return holds

    def _device_gone(self, rule: Rule, runtime: _RuleRuntime) -> bool:
        """Whether the device of a rule with `stale_s` has been unreachable
        for that long. While it is unreachable for less, a timer is kept
        that looks again when the time is up.

        Unreachable is counted from when the engine first found it so: from
        the input manager's report, or from the first look by a rule. A
        device that has not been heard since the engine started therefore
        counts from the start, and a rule on it comes to "off" (after
        stale_s and hold_s) instead of waiting for it for ever.
        """
        trigger = rule.trigger
        device = trigger.sink_id
        if self.input_manager.is_connected(device):
            self._unreachable_since.pop(device, None)
            self._cancel_stale_timer(runtime)
            runtime.stale = False
            return False
        if runtime.stale:
            return True
        now = self._monotonic()
        left = trigger.stale_s - (now - self._unreachable_since.setdefault(device, now))
        if left <= 0:
            self._cancel_stale_timer(runtime)
            runtime.stale = True
            logger.info(f"Rule {rule.name}: {device} unreachable for {trigger.stale_s:g} s")
            return True
        timers = self._timers()
        if runtime.stale_timer is None and timers is not None:
            runtime.stale_timer = timers.call_later(left, self._on_stale_timer, rule, runtime)
        return False

    def _on_stale_timer(self, rule: Rule, runtime: _RuleRuntime) -> None:
        """A rule's device has stayed unreachable for stale_s, unless it
        came back just now."""
        runtime.stale_timer = None
        if self._runtime.get(rule.id) is not runtime or self._rules.get(rule.id) is not rule:
            return
        if not self._running or not rule.enabled:
            return
        try:
            if not self.input_manager.is_connected(rule.trigger.sink_id):
                # Said here, not worked out again from the clock: a timer
                # may end a hair early, and must not start another.
                runtime.stale = True
                logger.info(
                    f"Rule {rule.name}: {rule.trigger.sink_id} unreachable "
                    f"for {rule.trigger.stale_s:g} s"
                )
            self._evaluate_level(rule)
        except Exception as e:
            logger.error(f"Rule {rule.name}: evaluation failed: {e}")

    def _step(self, rule: Rule, runtime: _RuleRuntime, event: Event) -> None:
        """Take one step of the rule's state machine and carry out what it
        asks for."""
        trigger = rule.trigger
        state, effects = step(runtime.state, event, trigger.for_s, trigger.hold_s)
        if state is not runtime.state:
            runtime.state = state
            runtime.since = time.mktime(self._wall_clock())
        for effect in effects:
            if effect is Effect.START_FOR_TIMER:
                self._start_timer(rule, runtime, trigger.for_s)
            elif effect is Effect.START_HOLD_TIMER:
                self._start_timer(rule, runtime, trigger.hold_s)
            elif effect is Effect.CANCEL_TIMER:
                self._cancel_timer(runtime)
            elif effect is Effect.RUN_ACTIONS:
                logger.info(f"Rule on: {rule.name}")
                rule.last_triggered = time.time()
                rule.trigger_count += 1
                self._queue_actions(rule, runtime, rule.actions)
            elif effect is Effect.RUN_EXIT_ACTIONS:
                logger.info(f"Rule off: {rule.name}")
                self._queue_actions(rule, runtime, rule.exit_actions)

    def _start_timer(self, rule: Rule, runtime: _RuleRuntime, seconds: float) -> None:
        self._cancel_timer(runtime)
        timers = self._timers()
        if timers is None:
            logger.warning(f"Rule {rule.name}: no event loop, so its timer cannot run")
            return
        runtime.timer_ends = timers.time() + seconds
        runtime.timer = timers.call_later(seconds, self._on_timer, rule, runtime)

    @staticmethod
    def _cancel_timer(runtime: _RuleRuntime) -> None:
        if runtime.timer is not None:
            runtime.timer.cancel()
        runtime.timer = None
        runtime.timer_ends = None

    @staticmethod
    def _cancel_stale_timer(runtime: _RuleRuntime) -> None:
        if runtime.stale_timer is not None:
            runtime.stale_timer.cancel()
        runtime.stale_timer = None

    def _cancel_timers(self, runtime: _RuleRuntime) -> None:
        """Every timer of a rule whose runtime is being dropped."""
        self._cancel_timer(runtime)
        self._cancel_stale_timer(runtime)

    def _on_timer(self, rule: Rule, runtime: _RuleRuntime) -> None:
        """A rule's for_s or hold_s timer ended."""
        runtime.timer = None
        runtime.timer_ends = None
        # A timer that outlived its rule's edit, disable or delete.
        if self._runtime.get(rule.id) is not runtime or self._rules.get(rule.id) is not rule:
            return
        if not self._running or not rule.enabled:
            return
        try:
            if (
                runtime.state is Level.WAITING_ON
                and rule.during is not None
                and self._window_state(rule.during) is False
            ):
                # The window closed during the wait and no scheduler pass
                # has come round to see it: the rule does not turn on.
                self._step(rule, runtime, Event.CONDITION_FALSE)
                return
            self._step(rule, runtime, Event.TIMER_ENDED)
        except Exception as e:
            logger.error(f"Rule {rule.name}: timer step failed: {e}")

    def _queue_actions(self, rule: Rule, runtime: _RuleRuntime, actions: list[Action]) -> None:
        """Run an action list of a level rule after the lists queued before
        it for the same rule, so that a slow `actions` list cannot be
        overtaken by the `exit_actions` that follow it."""
        if not actions:
            return
        loop = self._event_loop
        if loop is None or not loop.is_running():
            logger.warning(f"No event loop available to execute rule: {rule.name}")
            return
        task = loop.create_task(self._run_in_turn(runtime.actions_tail, list(actions)))
        runtime.actions_tail = task
        self._action_tasks.add(task)
        task.add_done_callback(self._action_tasks.discard)

    async def _run_in_turn(self, before: asyncio.Future | None, actions: list[Action]) -> None:
        if before is not None:
            await asyncio.wait([before])
        await self._execute_actions(actions)

    # ==================== The scheduler ====================

    async def _schedule_loop(self) -> None:
        """Make a scheduler pass every SCHEDULE_TICK_S seconds.

        This loop must never die except on cancellation: a single transient
        error (including a concurrent rule mutation from a Flask thread) would
        otherwise permanently stop all schedule-triggered rules with no
        recovery. Each tick is fully guarded, and rules are snapshotted before
        iteration to avoid "dictionary changed size during iteration".
        """
        while True:
            try:
                await asyncio.sleep(self.SCHEDULE_TICK_S)
                await self._scheduler_pass()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Schedule loop error (continuing): {e}")

    async def _scheduler_pass(self) -> None:
        """One pass: every rule with a time window is evaluated for the time
        as it is now, and every schedule rule against the minutes since the
        previous pass."""
        now = self._wall_clock()
        minutes = self._minutes_to_check(now)
        rules = list(self._rules.values())
        for rule in rules:
            if rule.is_level and rule.windows():
                try:
                    self._evaluate_level(rule)
                except Exception as e:
                    logger.error(f"Window eval error for {rule.name}: {e}")
        for rule in rules:
            if not rule.enabled or rule.trigger.type != TriggerType.SCHEDULE:
                continue
            try:
                await self._evaluate_schedule(rule, minutes)
            except Exception as e:
                logger.error(f"Schedule eval error for {rule.name}: {e}")

    def _minutes_to_check(self, now: time.struct_time) -> list[tuple[int, tuple[int, ...]]]:
        """The wall minutes this pass answers for, oldest first.

        Normally the current minute alone. After a late pass, every minute
        since the previous one, as far back as SCHEDULE_CATCH_UP_MAX_S. Each
        comes with the wall minutes just before it that never existed: on
        the night the clocks go forward, 03:00 comes with 02:00 to 02:59, so
        a time in the skipped hour fires at the first minute after the jump.
        """
        this_minute = int(time.mktime(now)) // SECONDS_PER_MINUTE
        last = self._last_pass_minute
        self._last_pass_minute = this_minute
        first = this_minute
        if last is not None and last < this_minute:
            furthest_back = this_minute - int(self.SCHEDULE_CATCH_UP_MAX_S // SECONDS_PER_MINUTE)
            first = max(last + 1, furthest_back)
        found = []
        for minute in range(first, this_minute + 1):
            wall = int(wall_minute(time.localtime(minute * SECONDS_PER_MINUTE)))
            before = int(wall_minute(time.localtime((minute - 1) * SECONDS_PER_MINUTE)))
            skipped = tuple(range(before + 1, wall)) if wall - before > 1 else ()
            found.append((wall, skipped))
        return found

    async def _evaluate_schedule(
        self, rule: Rule, minutes: list[tuple[int, tuple[int, ...]]]
    ) -> None:
        """Fire a schedule rule if one of the pass's minutes is its moment."""
        trigger = rule.trigger
        if self._runtime_for(rule).problem:
            return
        # Deduplicate by wall-clock minute: a rule does not fire again for a
        # minute it has fired for, which includes the hour the wall clock
        # shows twice when the clocks go back.
        last = self._last_schedule_check.get(rule.id)
        for wall, skipped in minutes:
            if last is not None and last - self.CLOCK_SET_BACK_MIN <= wall <= last:
                continue
            if not any(self._moment_matches(trigger, minute) for minute in (*skipped, wall)):
                continue
            # One firing per pass, however many of its minutes matched, and
            # the mark covers them all.
            self._last_schedule_check[rule.id] = max(w for w, _ in minutes)

            # Apply jitter: delay execution by a random amount. Fire in a detached
            # task rather than sleeping inline — sleeping here would block the whole
            # scheduler loop for up to jitter_minutes, so later rules in the same
            # pass would be evaluated minutes late against a stale `now`.
            jitter_secs = (
                random.uniform(0, trigger.jitter_minutes * 60) if trigger.jitter_minutes > 0 else 0
            )
            if jitter_secs > 0:
                logger.info(
                    f"Schedule rule {rule.name} matched, firing in {jitter_secs:.0f}s (jitter)"
                )
                task = asyncio.create_task(self._fire_schedule(rule, jitter_secs))
                self._jitter_tasks.add(task)
                task.add_done_callback(self._jitter_tasks.discard)
            else:
                logger.info(f"Schedule rule {rule.name} matched, firing now")
                await self._fire_schedule(rule, 0)
            return

    def _moment_matches(self, trigger: Trigger, wall: int) -> bool:
        """Is this wall minute a moment of the schedule trigger?"""
        if trigger.at is not None:
            if self._sun is None:
                return False  # no location yet: the rule waits for one
            return sun_moment_is(trigger.at, trigger.offset_min, trigger.days, wall, self._sun)
        # The wall minute's own date and time, read back as fields.
        moment = time.gmtime(wall * SECONDS_PER_MINUTE)
        if trigger.days and DAY_NAMES[moment.tm_wday] not in [day_key(d) for d in trigger.days]:
            return False
        return self._cron_matches(trigger.cron, moment)

    async def _fire_schedule(self, rule: Rule, delay: float) -> None:
        """Fire a matched schedule rule, optionally after a jitter delay."""
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            rule.last_triggered = time.time()
            rule.trigger_count += 1
            await self._execute_actions(list(rule.actions))
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Schedule fire failed for {rule.name}: {e}")

    @staticmethod
    def _cron_matches(expr: str, now: time.struct_time) -> bool:
        """Match a 5-field cron expression against a time.

        Fields: minute hour day-of-month month day-of-week
        Supports: *, specific values, comma-separated, ranges (1-5), steps (*/10).
        Day-of-week: mon..sun, or a number with 0=Mon..6=Sun (also 7=Sun).
        Note that standard cron counts 0 as Sunday; the names are the same
        everywhere.
        """
        parts = expr.strip().split()
        if len(parts) != 5:
            return False

        values = [now.tm_min, now.tm_hour, now.tm_mday, now.tm_mon, now.tm_wday]
        # Smallest legal value per field (minute, hour, day-of-month, month, dow)
        field_mins = [0, 0, 1, 1, 0]
        dow_flags = [False, False, False, False, True]

        for field_str, current, fmin, is_dow in zip(parts, values, field_mins, dow_flags):
            if not _cron_field_matches(field_str, current, fmin, is_dow):
                return False
        return True

    # ==================== Action Execution ====================

    async def _execute_actions(self, actions: list[Action]) -> None:
        """Execute a list of actions in order. One that fails is logged and
        the rest still run."""
        for action in actions:
            try:
                await self._execute_action(action)
            except Exception as e:
                logger.error(f"Error executing action {action.type.value}: {e}")

    async def _execute_action(self, action: Action) -> None:
        """Execute a single action."""
        logger.debug(f"Executing action: {action.type.value} on {action.target_id}")

        if action.type == ActionType.SET_CONTROL:
            await self._action_set_control(action)
        elif action.type == ActionType.ENABLE_ROUTE:
            await self._action_enable_route(action)
        elif action.type == ActionType.DISABLE_ROUTE:
            await self._action_disable_route(action)
        elif action.type == ActionType.ENABLE_SOURCE:
            await self._action_enable_source(action)
        elif action.type == ActionType.DISABLE_SOURCE:
            await self._action_disable_source(action)
        elif action.type == ActionType.SET_PIXEL:
            await self._action_set_pixel(action)
        elif action.type == ActionType.FILL_SOLID:
            await self._action_fill_solid(action)
        elif action.type == ActionType.CLEAR:
            await self._action_clear(action)
        elif action.type == ActionType.START_SEQUENCE:
            await self._action_start_sequence(action)
        elif action.type == ActionType.STOP_SEQUENCE:
            await self._action_stop_sequence(action)
        else:
            logger.warning(f"Unknown action type: {action.type}")

    async def _action_enable_route(self, action: Action) -> None:
        """Enable a route."""
        success = await self.router.enable_route(action.target_id)
        if success:
            logger.info(f"Enabled route: {action.target_id}")
        else:
            logger.warning(f"Failed to enable route: {action.target_id}")

    async def _action_disable_route(self, action: Action) -> None:
        """Disable a route."""
        success = await self.router.disable_route(action.target_id)
        if success:
            logger.info(f"Disabled route: {action.target_id}")
        else:
            logger.warning(f"Failed to disable route: {action.target_id}")

    async def _action_set_control(self, action: Action) -> None:
        """Set a control value on a sink."""
        if not action.control_id:
            logger.warning("SET_CONTROL action missing control_id")
            return

        sink = self.controller.get_sink(action.target_id)
        if not sink:
            logger.warning(f"Sink not found for SET_CONTROL: {action.target_id}")
            return

        success = await self.controller.set_device_control(sink, action.control_id, action.value)
        if success:
            logger.info(f"Set {action.control_id}={action.value} on sink {sink.name}")
        else:
            logger.warning(f"Failed to set control on sink {sink.name}")

    async def _action_enable_source(self, action: Action) -> None:
        """Enable a virtual source."""
        if not self.virtual_source_manager:
            logger.warning("Virtual source manager not available")
            return

        source = self.virtual_source_manager.get(action.target_id)
        if not source:
            logger.warning(f"Virtual source not found: {action.target_id}")
            return

        source.start()
        logger.info(f"Enabled virtual source: {source.name}")

    async def _action_disable_source(self, action: Action) -> None:
        """Disable a virtual source."""
        if not self.virtual_source_manager:
            logger.warning("Virtual source manager not available")
            return

        source = self.virtual_source_manager.get(action.target_id)
        if not source:
            logger.warning(f"Virtual source not found: {action.target_id}")
            return

        source.stop()
        logger.info(f"Disabled virtual source: {source.name}")

    @staticmethod
    def _parse_color(value: str | list | tuple) -> tuple[int, int, int]:
        """Parse a color from hex string or RGB list."""
        if isinstance(value, str) and value.startswith("#"):
            h = value.lstrip("#")
            return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
        if isinstance(value, (list, tuple)) and len(value) >= 3:
            return (int(value[0]), int(value[1]), int(value[2]))
        return (255, 255, 255)

    async def _action_set_pixel(self, action: Action) -> None:
        """Set a single pixel on a sink, preserving other pixels."""
        if not self.sink_controller:
            logger.warning("Sink controller not available for SET_PIXEL")
            return

        if not isinstance(action.value, dict):
            logger.warning("SET_PIXEL action requires value dict with index and color")
            return

        index = int(action.value.get("index", 0))
        color = list(self._parse_color(action.value.get("color", "#ffffff")))
        result = await self.sink_controller.paint_pixels(
            action.target_id,
            {"index": index, "color": color},
        )
        if result.get("status") == "ok":
            logger.info(f"Set pixel {index} to {color} on {action.target_id}")
        else:
            logger.warning(f"Failed to set pixel: {result.get('message')}")

    async def _action_fill_solid(self, action: Action) -> None:
        """Fill a sink with a solid color."""
        if not self.sink_controller:
            logger.warning("Sink controller not available for FILL_SOLID")
            return

        if isinstance(action.value, dict):
            color = self._parse_color(action.value.get("color", "#ffffff"))
        else:
            color = self._parse_color(action.value)
        result = await self.sink_controller.fill_solid(action.target_id, color)
        if result.get("status") == "ok":
            logger.info(f"Filled {action.target_id} with {color}")
        else:
            logger.warning(f"Failed to fill: {result.get('message')}")

    async def _action_clear(self, action: Action) -> None:
        """Clear a sink (fill black)."""
        if not self.sink_controller:
            logger.warning("Sink controller not available for CLEAR")
            return

        result = await self.sink_controller.clear(action.target_id)
        if result.get("status") == "ok":
            logger.info(f"Cleared {action.target_id}")
        else:
            logger.warning(f"Failed to clear: {result.get('message')}")

    async def _action_start_sequence(self, action: Action) -> None:
        """Start a sequence."""
        if not self.sequence_manager:
            logger.warning("Sequence manager not available")
            return
        seq = self.sequence_manager.get(action.target_id) or self.sequence_manager.get_by_name(
            action.target_id
        )
        if not seq:
            logger.warning(f"Sequence not found: {action.target_id}")
            return
        await self.sequence_manager.start_sequence(seq.id)

    async def _action_stop_sequence(self, action: Action) -> None:
        """Stop a sequence."""
        if not self.sequence_manager:
            logger.warning("Sequence manager not available")
            return
        seq = self.sequence_manager.get(action.target_id) or self.sequence_manager.get_by_name(
            action.target_id
        )
        if not seq:
            logger.warning(f"Sequence not found: {action.target_id}")
            return
        await self.sequence_manager.stop_sequence(seq.id)
