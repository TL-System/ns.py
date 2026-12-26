"""Count SimPy steps and observe the port on both sides of a delivery."""

from collections.abc import Callable, Generator
from math import inf

import pytest
import simpy

from ns.packet.packet import Packet
from ns.port.port import Port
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
        self, packet: Packet, upstream_update: Callable[[Packet], None] | None = None,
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
    retained: bool, rate: int,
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


@pytest.mark.parametrize("retained", [False, True])
@pytest.mark.parametrize("earlier_origin", [False, True])
def test_departure_tie_counts_until_next_nanosecond(
    retained: bool, earlier_origin: bool,
) -> None:
    env = simpy.Environment()
    port = Port(
        env, 8e9, qlimit=1, zero_downstream_buffer=retained, origin=Origin(1),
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
