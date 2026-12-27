"""Count SimPy steps and observe the port on both sides of a delivery."""

from collections.abc import Callable, Generator
from math import inf

import pytest
import simpy

from ns.packet.packet import Packet
from ns.port.port import Port
from ns.port.wire import Wire
from ns.utils.retained_store import RetainedStore
from ns.utils.schedule import Origin, call_at, seconds, to_ns


def drain(env: simpy.Environment) -> int:
    steps = 0
    while env.peek() != inf:
        env.step()
        steps += 1
    return steps


class Sink:
    def __init__(self, env: simpy.Environment) -> None:
        self.env = env
        self.received: list[tuple[int, int]] = []

    def put(
        self,
        packet: Packet,
        upstream_update: Callable[[Packet], None] | None = None,
        upstream_store: RetainedStore | None = None,
    ) -> None:
        self.received.append((to_ns(self.env.now), packet.packet_id))
        if upstream_store is not None:
            assert upstream_update is not None
            assert upstream_store.get(packet) is packet
            upstream_update(packet)


@pytest.mark.parametrize("retained", [False, True])
@pytest.mark.parametrize("rate", [0, 8_000_000_000])
def test_one_event_per_serialization_and_none_for_unlimited_rate(
    retained: bool,
    rate: int,
) -> None:
    env = simpy.Environment()
    port = Port(env, rate, qlimit=10, zero_downstream_buffer=retained)
    sink = Sink(env)
    port.out = sink
    admitted = port.put(Packet(0, 1, 0))
    assert admitted is not None and admitted.processed
    for i in range(1, 10):
        assert port.put(Packet(0, 1, i)) is admitted
    assert port.put(Packet(0, 1, 10)) is None
    assert len(sink.received) == (0 if rate else 10)
    pending = list(range(10)) if rate else []
    assert [item.packet_id for item in port.store.items] == pending
    assert drain(env) == (10 if rate else 0)
    assert sink.received == [(i + 1 if rate else 0, i) for i in range(10)]
    assert port.byte_size == port.busy == 0
    assert not port.store.items


def test_rate_at_arrival_output_at_delivery_and_rounding_per_packet() -> None:
    env = simpy.Environment()
    port = Port(env, 3_000_000_000)

    def source() -> Generator[simpy.Event, None, None]:
        """A yielding source can enqueue a whole burst without advancing time."""
        for i in range(3):
            event = port.put(Packet(0, 1, i))
            assert event is not None
            yield event
        assert env.now == 0
        port.rate = 8_000_000_000
        port.put(Packet(0, 1, 3))

    env.process(source())
    env.run(until=seconds(1))
    first, rest = Sink(env), Sink(env)
    port.out = first
    env.run(until=seconds(5))
    port.out = rest
    env.run()
    # A byte is 8 bits, so at 3 Gbit/s each 8/3 ns service rounds up to 3 ns.
    assert first.received == [(3, 0)]
    assert rest.received == [(6, 1), (9, 2), (10, 3)]


def test_unlimited_arrival_during_a_backlog_frees_its_waiting_slot() -> None:
    env = simpy.Environment()
    port = Port(env, 8e9, waiting_limit=2)
    port.out = Sink(env)
    port.put(Packet(0, 2, 0))
    port.put(Packet(0, 2, 1))
    assert port.put(Packet(0, 1, 2)) is None  # Both starts are at or after 0.
    env.run(until=seconds(1))
    port.rate = 0
    assert port.put(Packet(env.now, 1, 3)) is not None
    assert port.out.received == [(1, 3)]
    env.run(until=seconds(2))
    port.rate = 8e9
    # Only packet 1 still counts as waiting. Its service starts at 2 ns.
    assert port.put(Packet(env.now, 1, 4)) is not None
    assert port.put(Packet(env.now, 1, 5)) is None
    env.run()
    assert port.out.received == [(1, 3), (2, 0), (4, 1), (5, 4)]


def test_negative_waiting_limit_is_rejected() -> None:
    with pytest.raises(ValueError, match="waiting_limit"):
        Port(simpy.Environment(), 8e9, waiting_limit=-1)


@pytest.mark.parametrize("retained", [False, True])
@pytest.mark.parametrize("earlier_origin", [False, True])
def test_departure_tie_counts_until_next_nanosecond(
    retained: bool,
    earlier_origin: bool,
) -> None:
    env = simpy.Environment()
    port = Port(
        env,
        8e9,
        qlimit=1,
        zero_downstream_buffer=retained,
        origin=Origin(1),
    )
    port.out = Sink(env)
    port.put(Packet(0, 1, 0))
    arrivals = Origin(0 if earlier_origin else 2)

    def arrive(i: int) -> None:
        accepted = port.put(Packet(env.now, 1, i)) is not None
        assert accepted == (i == 2)

    for i in (1, 2):
        call_at(env, i, arrive, i, key=arrivals.draw())
    env.run()
    assert port.out.received == [(1, 0), (3, 2)]


def test_delivery_releases_before_synchronous_feedback() -> None:
    env = simpy.Environment()
    port = Port(env, 8e9, qlimit=2)
    times: list[int] = []

    class Loop:
        def put(self, packet: Packet) -> None:
            assert port.busy == port.busy_packet_size == port.byte_size == 0
            assert not port.store.items
            times.append(to_ns(env.now))
            if len(times) < 3:
                assert port.put(packet) is not None

    port.out = Loop()
    port.put(Packet(0, 1, 0))
    env.run()
    assert times == [1, 2, 3]


def test_wire_draws_on_entry_and_schedules_only_survivors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = simpy.Environment()
    draws: list[str] = []
    delays = iter([2.6e-9, 0.1e-9, 4.4e-9])

    def loss(packet_id: int) -> float:
        draws.append(f"loss {packet_id}")
        return 1 if packet_id == 1 else 0

    def delay() -> float:
        draws.append("delay")
        return next(delays)

    monkeypatch.setattr("ns.port.wire.random.uniform", lambda *_: 0.5)
    wire = Wire(env, delay, loss)
    accepted = wire.put(Packet(0, 1, 0))
    assert accepted is not None and accepted.processed
    assert wire.put(Packet(0, 1, 1)) is None
    assert wire.put(Packet(0, 1, 2)) is accepted
    assert wire.put(Packet(0, 1, 3)) is accepted
    assert draws == ["loss 0", "delay", "loss 1", "loss 2", "delay", "loss 3", "delay"]
    wire.out = Sink(env)
    assert drain(env) == 3
    assert wire.out.received == [(3, 0), (3, 2), (4, 3)]
    assert wire.packets_rec == 4


@pytest.mark.parametrize("start", [0.75e-9, seconds(1)])
def test_wire_rounds_entry_to_the_nearest_nanosecond(start: float) -> None:
    env = simpy.Environment(initial_time=start)
    wire = Wire(env, lambda: seconds(2))
    wire.out = Sink(env)
    wire.put(Packet(start, 1, 0))
    env.run()
    assert env.now == seconds(3)


def test_wire_does_not_add_a_nanosecond_for_float_addition_error() -> None:
    env = simpy.Environment(initial_time=0.1 + 0.2)
    wire = Wire(env, lambda: seconds(100))
    wire.out = Sink(env)
    wire.put(Packet(env.now, 1, 0))
    env.run()
    assert env.now == seconds(300_000_100)


def test_wire_keeps_exact_delivery_times_after_repeated_timeouts() -> None:
    env = simpy.Environment()
    wire = Wire(env, lambda: seconds(100))
    wire.out = Sink(env)

    def send() -> Generator[simpy.Event, None, None]:
        """Send every 0.1 s using SimPy's floating-point clock."""
        for i in range(1, 101):
            yield env.timeout(0.1)
            wire.put(Packet(env.now, 1, i))

    env.process(send())
    env.run()
    assert wire.out.received == [(i * 100_000_000 + 100, i) for i in range(1, 101)]


def test_wire_shares_port_origin_and_preserves_order_at_zero_delay() -> None:
    env = simpy.Environment()
    sink = Sink(env)
    port = Port(env, 8e9, origin=Origin(1))
    wire = Wire(env, lambda: 0, origin=port.origin)
    port.out, wire.out = wire, sink
    other = Wire(env, lambda: seconds(1), origin=Origin(2))
    other.out = sink
    other.put(Packet(0, 1, 2))
    port.put(Packet(0, 1, 0))
    port.put(Packet(0, 0, 1))
    assert drain(env) == 5
    assert sink.received == [(1, 0), (1, 1), (1, 2)]
