"""DRR visits on an 8 Gb/s port. Each byte takes one nanosecond."""

import pytest
import simpy

from ns.packet.packet import Packet
from ns.scheduler.drr import DRRServer
from ns.scheduler.wrr import WRRServer
from ns.utils.schedule import call_at, to_ns


def run(
    weights: list[int],
    bursts: list[tuple[int, int, int, int]],
    *,
    small: int | None = None,
) -> list[tuple[int, int]]:
    """Each burst gives the arrival time, class, packet count and size. Return service starts."""
    env = simpy.Environment()
    server = DRRServer(env, 8e9, weights)
    starts: list[tuple[int, int]] = []

    class Sink:
        def put(self, packet: Packet) -> None:
            end = to_ns(env.now)
            assert isinstance(packet.flow_id, int)
            starts.append((end - int(packet.size), packet.flow_id))
            if packet.flow_id == small and len(starts) < 40:
                # One packet at a time. Its successor arrives 200 ns after it leaves.
                successor = Packet(env.now, 500, number + len(starts), flow_id=packet.flow_id)
                call_at(env, end + 200, server.put, successor)

    server.out = Sink()
    number = 0
    for time, cls, count, size in bursts:
        for _ in range(count):
            call_at(env, time, server.put, Packet(0, size, number, flow_id=cls))
            number += 1
    env.run()
    return starts


def test_first_visit_begins_at_zero() -> None:
    env = simpy.Environment()
    assert DRRServer(env, 8e9, [1, 1, 1])._cursor == 2
    assert WRRServer(env, 8e9, [1, 1, 1])._cursor == 0


@pytest.mark.parametrize(
    ("weight", "count", "size", "before", "start"),
    [(8, 20, 1500, 8, 12_000), (1, 10, 9000, 6, 9_000)],
)
def test_first_packet_of_a_late_class(weight, count, size, before, start) -> None:
    # Class 0 spends a full visit first. A jumbo needs six visits of class 1.
    starts = run([weight, 1], [(0, 0, count, 1500), (100, 1, 1, size)])
    assert [cls for _, cls in starts] == [0] * before + [1] + [0] * (count - before)
    assert starts[before] == (start, 1)


@pytest.mark.parametrize(
    ("weights", "bursts", "order"),
    [
        ([2, 1], [(0, 0, 8, 1500), (100, 1, 3, 1500)], [0, 0, 1] * 3 + [0, 0]),
        ([1, 1], [(0, 0, 12, 500), (100, 1, 6, 500)], [0, 0, 0, 1, 1, 1] * 2 + [0] * 6),
        ([1, 1, 1], [(0, 0, 4, 750), (0, 1, 4, 750), (100, 2, 4, 750)], [0, 0, 1, 1, 2, 2] * 2),
        # Backlogged classes each get one visit between visits of either other class.
        (
            [1, 1, 1],
            [(0, 0, 9, 500), (100, 1, 9, 500), (200, 2, 9, 500)],
            [0, 0, 0, 1, 1, 1, 2, 2, 2] * 3,
        ),
        # Draining a class loses its credit. Empty classes also earn nothing.
        (
            [1, 1],
            [(0, 0, 1, 500), (0, 1, 3, 1500), (600, 0, 1, 1500), (600, 0, 1, 1000)],
            [0, 1] * 3,
        ),
        ([1, 1], [(0, 0, 6, 1500), (4600, 1, 2, 1000)], [0, 0, 0, 0, 1, 0, 1, 0]),
    ],
)
def test_visits(weights, bursts, order) -> None:
    starts = run(weights, bursts)
    assert [cls for _, cls in starts] == order


@pytest.mark.parametrize("small", [0, 1])
def test_a_window_of_one_packet_gets_the_same_share_in_either_class(small: int) -> None:
    starts = run([1, 1], [(0, 1 - small, 40, 500), (100, small, 1, 500)], small=small)
    assert [cls for _, cls in starts[:40]] == [1 - small, 1 - small, 1 - small, small] * 10


@pytest.mark.parametrize(
    ("paused", "credit", "packets", "winner", "left"),
    [
        (True, 200, [(0, 1500), (0, 1500), (1, 1500)], 0, 200),
        (False, 1000, [(0, 1500), (1, 500), (1, 1500)], 1, 500),
    ],
)
def test_paused_class_keeps_credit_and_spends_it_first(
    paused, credit, packets, winner, left
) -> None:
    env = simpy.Environment()
    server = DRRServer(env, 8e9, [1, 1])
    server._cursor = 0
    server.deficit[1] = credit
    server.pause(1)
    for i, (cls, size) in enumerate(packets):
        server.put(Packet(0, size, i, flow_id=cls))
    if not paused:
        server.resume(1)
    env.run(until=1e-9)
    assert server.current_class == winner
    assert server._cursor == winner
    assert server.deficit == {0: 0, 1: left}
