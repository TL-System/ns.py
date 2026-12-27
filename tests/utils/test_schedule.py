"""Check absolute callbacks alongside ordinary SimPy processes."""

from collections.abc import Generator
import math
from random import Random
from weakref import ref

import pytest
import simpy
from simpy.events import NORMAL

from ns.packet.packet import Packet
from ns.utils.schedule import (
    ARRIVAL,
    SERVICE,
    TIMER,
    Origin,
    call_at,
    processed,
    seconds,
    serialization_ns,
    to_ns,
)


def test_nanosecond_round_trip_and_rounding() -> None:
    end = 26 * 86_400 * 1_000_000_000
    for ns in [0, 1, 290_000_000, end - 1, end]:
        assert to_ns(seconds(ns)) == ns
    assert to_ns(0.1 + 0.2) == 300_000_000
    assert to_ns(1.49e-9) == 1
    assert to_ns(1.51e-9) == 2


@pytest.mark.parametrize(
    ("size", "rate", "duration"),
    [
        (0, 1_000_000_000, 0),
        (1024, 1_000_000_000, 8192),
        (1, 3_000_000_000, 3),
        (1.25, 3_000_000_000, 4),
        # The quotient exceeds an integer by only 1 / rate, lost in a float.
        (8_000_000_000, 8_000_000_001, 8_000_000_000),
    ],
)
def test_serialization_rounds_up_for_int_and_float_rates(
    size: float, rate: int, duration: int
) -> None:
    assert serialization_ns(size, rate) == duration
    assert serialization_ns(float(size), float(rate)) == duration


def test_serialization_requires_a_positive_rate() -> None:
    with pytest.raises(ValueError, match="rate"):
        serialization_ns(512, 0)


def test_origin_numbers_and_sequences() -> None:
    first, second = Origin(), Origin()
    assert first.draw() + (1 << 64) == second.draw()
    host = Origin(7)
    assert host.draw() == 8 << 64
    assert host.draw() == (8 << 64) + 1


def test_shuffled_events_follow_days_keys_after_ordinary_user_arrivals() -> None:
    env = simpy.Environment()
    rng = Random(7)
    observed: list[tuple[int, int, int, int]] = []

    def record(row: tuple[int, int, int, int]) -> None:
        assert env.now == seconds(row[0])
        observed.append(row)

    events = []
    for number in (5, 0, 3, 1):
        origin = Origin(number)
        for seq in range(100):
            ns = rng.randint(1, 5)
            phase = rng.choice([ARRIVAL, TIMER, SERVICE])
            events.append(((ns, phase, number, seq), origin.draw()))
    rng.shuffle(events)
    for row, key in events:
        call_at(env, row[0], record, row, row[1], key)

    def user() -> Generator[simpy.Event, None, None]:
        """Join the third nanosecond with SimPy's own arrival counter."""
        yield env.timeout(seconds(3))
        observed.append((to_ns(env.now), ARRIVAL, -1, 0))

    env.process(user())
    env.run()
    expected = [row for row, _ in events] + [(3, ARRIVAL, -1, 0)]
    assert observed == sorted(expected)


def test_same_nanosecond_in_a_user_process_never_moves_time_backwards() -> None:
    env = simpy.Environment(initial_time=0.1 + 0.2)
    start = env.now
    seen: list[float] = []
    call_at(env, to_ns(start), lambda _: seen.append(env.now), None)
    env.run()
    assert seen == [start]


def test_simpy_queue_layout_and_step_contract() -> None:
    env = simpy.Environment(initial_time=0.03)
    native = env.timeout(0)
    calls: list[tuple[str, float]] = []

    def record(label: str) -> None:
        calls.append((label, env.now))

    # Converting this absolute time to a delay would give 0.29000000000000004.
    event = call_at(env, 290_000_000, record, "expiry", TIMER)
    assert isinstance(event, simpy.Event)
    assert (ARRIVAL, TIMER, SERVICE) == (NORMAL, 2, 3)
    assert env._queue == [(0.03, NORMAL, 0, native), (0.29, TIMER, 1, event)]
    assert event.triggered and event.ok and not event.processed
    env.step()
    assert native.processed and not calls
    env.step()
    assert calls == [("expiry", 0.29)]
    assert event.processed and env.peek() == math.inf


def test_calls_share_one_simpy_callback_but_keep_their_own_arguments() -> None:
    env = simpy.Environment()
    calls: list[str] = []
    first = call_at(env, 1, calls.append, "first")
    second = call_at(env, 1, calls.append, "second")
    # A fresh closure for each hop would defeat the allocation saving.
    assert first.callbacks[0] is second.callbacks[0]

    env.run(until=seconds(1))
    assert not calls and env.peek() == seconds(1)
    env.run(until=first)
    assert calls == ["first"]
    env.run()
    assert calls == ["first", "second"]
    assert second.processed and env.peek() == math.inf


def test_call_exception_reaches_run_and_leaves_other_calls_pending() -> None:
    env = simpy.Environment()
    calls: list[int] = []
    error = ValueError("failed delivery")

    def fail(exc: ValueError) -> None:
        raise exc

    call_at(env, 1, fail, error)
    call_at(env, 2, calls.append, 2)
    with pytest.raises(ValueError) as caught:
        env.run()
    assert caught.value is error
    assert env.now == seconds(1) and env.peek() == seconds(2)
    env.run()
    assert calls == [2]


def test_keeping_a_processed_call_does_not_keep_the_packet_alive() -> None:
    env = simpy.Environment()
    received = env.event()
    packet = Packet(0, 100, 1)
    receiver_ref, packet_ref = ref(received), ref(packet)
    handle = call_at(env, 1, received.succeed, packet)
    del received, packet
    env.run()
    assert handle.processed
    assert receiver_ref() is None and packet_ref() is None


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
        "delivery",
        "resumed",
        "next delivery",
        "arrival",
        "timer",
        "service",
    ]


def test_cancel_removes_only_that_call_and_is_safe_to_repeat() -> None:
    env = simpy.Environment()
    calls: list[int] = []
    events = [call_at(env, to_ns(t), calls.append, t, ARRIVAL) for t in (2, 1, 3, 4)]
    events[1].cancel()
    events[1].cancel()
    events[-1].cancel()
    env.run()
    events[0].cancel()
    assert calls == [2, 3]
    assert env.now == 3


@pytest.mark.parametrize("time", [500_000_000, math.nan, math.inf])
def test_rejects_past_or_nonfinite_times(time: int) -> None:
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
