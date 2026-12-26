"""Check absolute callbacks alongside ordinary SimPy processes."""

from collections.abc import Generator
import math

import pytest
import simpy
from simpy.events import NORMAL

from ns.utils.schedule import ARRIVAL, SERVICE, TIMER, call_at, processed


def test_simpy_queue_layout_and_step_contract() -> None:
    env = simpy.Environment(initial_time=0.03)
    native = env.timeout(0)
    calls: list[tuple[str, float]] = []

    def record(label: str) -> None:
        calls.append((label, env.now))

    # Converting this absolute time to a delay would give 0.29000000000000004.
    event = call_at(env, 0.29, record, "expiry", TIMER)
    assert isinstance(event, simpy.Event)
    assert (ARRIVAL, TIMER, SERVICE) == (NORMAL, 2, 3)
    assert env._queue == [(0.03, NORMAL, 0, native), (0.29, TIMER, 1, event)]
    assert event.triggered and event.ok and not event.processed
    env.step()
    assert native.processed and not calls
    env.step()
    assert calls == [("expiry", 0.29)]
    assert event.processed and env.peek() == math.inf


def test_same_time_phases_include_user_processes_and_preserve_order() -> None:
    env = simpy.Environment()
    order: list[str] = []
    call_at(env, 1, order.append, "service", SERVICE)
    call_at(env, 1, order.append, "timer", TIMER)
    first = call_at(env, 1, order.append, "delivery", ARRIVAL)
    call_at(env, 1, order.append, "next delivery", ARRIVAL)

    def user() -> Generator[simpy.Event, None, None]:
        """Resume on delivery, then wait another turn at the same instant."""
        yield first
        order.append("resumed")
        yield env.timeout(0)
        order.append("arrival")

    env.process(user())
    env.run()
    assert order == [
        "delivery", "resumed", "next delivery", "arrival", "timer", "service"
    ]


def test_cancel_removes_only_that_call_and_is_safe_to_repeat() -> None:
    env = simpy.Environment()
    calls: list[int] = []
    events = [call_at(env, t, calls.append, t, ARRIVAL) for t in (2, 1, 3, 4)]
    events[1].cancel()
    events[1].cancel()
    events[-1].cancel()
    env.run()
    events[0].cancel()
    assert calls == [2, 3]
    assert env.now == 3


@pytest.mark.parametrize("time", [0.5, math.nan, math.inf])
def test_rejects_past_or_nonfinite_times(time: float) -> None:
    env = simpy.Environment(initial_time=1)
    with pytest.raises(ValueError, match="time"):
        call_at(env, time, print, None, ARRIVAL)
    assert env.peek() == math.inf


def test_yielding_the_same_processed_event_twice_needs_no_extra_step() -> None:
    env = simpy.Environment(initial_time=3)
    admitted = processed(env)
    assert admitted.triggered and admitted.ok and admitted.processed
    assert env.peek() == math.inf
    times: list[float] = []

    def send() -> Generator[simpy.Event, None, None]:
        """Both admissions should complete in the process's initial turn."""
        for _ in range(2):
            yield admitted
            times.append(env.now)

    sender = env.process(send())
    env.step()
    assert times == [3, 3]
    env.step()  # Process completion.
    assert sender.processed and env.peek() == math.inf
