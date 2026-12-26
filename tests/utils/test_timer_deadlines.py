"""Timer deadlines observed through the SimPy clock and public events."""

from collections.abc import Generator
import math

import pytest
import simpy

from ns.utils.schedule import SERVICE, TIMER, Origin, call_at, seconds, to_ns
from ns.utils.timer import Timer


def test_later_restarts_keep_one_wakeup_and_recheck_the_latest_deadline() -> None:
    env = simpy.Environment()
    calls: list[tuple[int, float]] = []

    def expired(timer_id: int) -> None:
        calls.append((timer_id, env.now))

    timer = Timer(env, 1, expired, 2)

    def postpone(_: None) -> None:
        for rto in range(3, 103):
            timer.restart(rto)
        # Still later than the pending check, even after shortening the timeout.
        timer.restart(6)
        timer.timer_id = 9
        assert env.peek() == 2

    call_at(env, to_ns(1), postpone, None)
    times: list[float] = []
    while env.peek() < math.inf:
        env.step()
        times.append(env.now)
    assert [t for t in times if 1 < t < 7] == [2]
    assert calls == [(9, 7)]
    assert env.now == 7


def test_earlier_deadlines_leave_no_stale_events_after_expiry() -> None:
    env = simpy.Environment(initial_time=0.03)
    calls: list[float] = []
    timer = Timer(env, 1, lambda _: calls.append(env.now), 10)

    def shorten(_: None) -> None:
        timer.restart(5)
        timer.restart(1)
        timer.restart(0.29, start_time=0)

    call_at(env, to_ns(env.now), shorten, None)
    env.run()
    assert calls == [0.29]
    assert env.now == 0.29


def test_interrupting_the_public_process_leaves_only_the_active_wait() -> None:
    env = simpy.Environment()
    calls: list[float] = []
    timer = Timer(env, 1, lambda _: calls.append(env.now), 100)
    call_at(env, to_ns(1), timer.action.interrupt, None)
    call_at(env, to_ns(2), timer.restart, 1)
    env.run()
    assert calls == [3]
    assert env.now == 3


def test_ack_at_deadline_cancels_timeout_before_timer_and_service_phases() -> None:
    env = simpy.Environment()
    order: list[str] = []
    acknowledged = Timer(env, 1, lambda _: order.append("spurious timeout"), 2)
    Timer(env, 2, lambda _: order.append("timeout"), 2)
    call_at(env, to_ns(2), order.append, "service", SERVICE)

    def ack() -> Generator[simpy.Event, None, None]:
        """Schedule an ordinary arrival after the two timers have started."""
        yield env.timeout(2)
        order.append("ACK")
        acknowledged.stop()

    env.process(ack())
    env.run()
    assert order == ["ACK", "timeout", "service"]


def test_stopping_finishes_the_waiting_process_without_advancing_to_expiry() -> None:
    env = simpy.Environment()
    finished: list[float] = []
    timer = Timer(env, 1, lambda _: finished.append(env.now), 100)

    def watch() -> Generator[simpy.Event, None, None]:
        """Wait on the timer's public process, even when it is stopped early."""
        yield timer.action
        finished.append(env.now)

    env.process(watch())
    call_at(env, to_ns(3), lambda _: timer.stop(), None)
    env.run()
    assert finished == [3]
    assert env.now == 100


@pytest.mark.parametrize("first_ns, second_ns", [(2, 3), (7, 7)])
def test_timer_ties_follow_last_arm_even_after_lazy_wakeups(
    first_ns: int, second_ns: int
) -> None:
    env = simpy.Environment()
    origin = Origin(2)
    order: list[int] = []
    first = Timer(env, 1, order.append, seconds(first_ns), origin=origin)
    second = Timer(env, 2, order.append, seconds(second_ns), origin=origin)

    def restart(_: None) -> None:
        second.restart(seconds(6))
        call_at(env, 7, order.append, 3, TIMER, origin.draw())
        first.restart(seconds(6))
        assert env.peek() == seconds(first_ns)

    call_at(env, 1, restart, None)
    env.run()
    assert order == [2, 3, 1]
    assert env.now == seconds(7)


def test_timer_adds_rounded_intervals_on_the_nanosecond_grid() -> None:
    env = simpy.Environment(initial_time=0.1)
    calls: list[float] = []
    timer = Timer(env, 1, lambda _: calls.append(env.now), 0.2)
    assert timer.timer_expiry == 0.3
    env.run()
    assert calls == [0.3]
