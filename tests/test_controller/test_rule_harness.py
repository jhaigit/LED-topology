"""The rule-test harness does what the tests that lean on it assume."""

from .rule_harness import DEVICE, FakeInputManager, ManualClock


def test_timers_run_in_order_each_at_its_own_time():
    clock = ManualClock()
    start = clock.time()
    ran = []
    clock.call_later(5, lambda: ran.append(("b", clock.time() - start)))
    clock.call_later(2, lambda: ran.append(("a", clock.time() - start)))
    clock.advance(1)
    assert ran == []
    clock.advance(10)
    assert ran == [("a", 2.0), ("b", 5.0)]
    assert clock.time() - start == 11.0
    assert clock.pending() == 0


def test_a_cancelled_timer_does_not_run():
    clock = ManualClock()
    ran = []
    timer = clock.call_later(2, ran.append, "x")
    assert clock.pending() == 1
    timer.cancel()
    assert timer.cancelled() and clock.pending() == 0
    clock.advance(10)
    assert ran == []


def test_a_timer_set_by_a_timer_runs_within_the_same_advance():
    clock = ManualClock()
    start = clock.time()
    ran = []

    def first():
        ran.append(("first", clock.time() - start))
        clock.call_later(3, lambda: ran.append(("second", clock.time() - start)))

    clock.call_later(2, first)
    clock.advance(10)
    assert ran == [("first", 2.0), ("second", 5.0)]


def test_the_wall_clock_moves_with_advance_and_alone_with_set_wall():
    clock = ManualClock("2026-12-10 18:00:10")
    now = clock.localtime()
    assert (now.tm_hour, now.tm_min, now.tm_sec, now.tm_wday) == (18, 0, 10, 3)  # a Thursday
    clock.advance(60)
    assert (clock.localtime().tm_min, clock.localtime().tm_sec) == (1, 10)

    ran = []
    clock.call_later(5, ran.append, "x")
    mono = clock.time()
    clock.set_wall("2026-12-11 06:30:00")
    assert clock.time() == mono and ran == []  # a clock step moves no timer
    assert (clock.localtime().tm_mday, clock.localtime().tm_hour) == (11, 6)


def test_input_events_carry_the_value_last_heard_as_the_old_one():
    inputs = FakeInputManager()
    heard = []
    inputs.add_listener(lambda *event: heard.append(event))
    inputs.set(DEVICE, 0, True, name="presence", input_type="motion")
    inputs.set(DEVICE, 0, True, name="presence", input_type="motion")  # unchanged: still told
    inputs.set(DEVICE, 0, False, name="presence", input_type="motion")
    assert heard == [
        (DEVICE, 0, "presence", "motion", None, True),
        (DEVICE, 0, "presence", "motion", True, True),
        (DEVICE, 0, "presence", "motion", True, False),
    ]
    inputs.remove_listener(inputs._listeners[0])
    inputs.set(DEVICE, 0, True)
    assert len(heard) == 3
