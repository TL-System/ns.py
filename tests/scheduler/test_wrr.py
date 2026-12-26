"""Packet-count shares and visits in weighted round robin."""

from collections import Counter

import pytest
import simpy

from ns.packet.packet import Packet
from ns.scheduler.wrr import WRRServer
from ns.utils.schedule import call_at, to_ns


class Sink:
    def __init__(self, env: simpy.Environment) -> None:
        self.env = env
        self.packets: list[Packet] = []
        self.times: list[int] = []

    def put(self, packet: Packet) -> None:
        self.packets.append(packet)
        self.times.append(to_ns(self.env.now))


def test_numeric_visits_share_packets_even_with_unequal_sizes() -> None:
    env = simpy.Environment()
    server = WRRServer(env, 8_000_000_000, {2: 2, 1: 3, 0: 1})
    server.out = sink = Sink(env)
    # Keep every class backlogged for two rounds. The weights count packets
    # even though a packet of class 0 costs ten times as much as one of class 1.
    for flow, size in [(2, 3), (1, 1), (0, 10)]:
        for i in range(6):
            server.put(Packet(0, size, i, flow_id=flow))
    env.run()
    flows = [p.flow_id for p in sink.packets]
    assert flows[:12] == [0, 1, 1, 1, 2, 2] * 2
    assert Counter(flows[:12]) == {0: 2, 1: 6, 2: 4}
    assert sink.times[:12] == [10, 11, 12, 13, 16, 19, 29, 30, 31, 32, 35, 38]
    assert flows[12:] == [0, 2, 2, 0, 0, 0]
    for flow in range(3):
        ids = [p.packet_id for p in sink.packets if p.flow_id == flow]
        assert ids == list(range(6))


def test_new_arrival_can_finish_the_current_visit() -> None:
    env = simpy.Environment()
    server = WRRServer(env, 8_000_000_000, [2, 1])
    server.out = sink = Sink(env)
    server.put(Packet(0, 4, 0))
    call_at(env, 1, server.put, Packet(0, 1, 1, flow_id=1))
    call_at(env, 2, server.put, Packet(0, 1, 2))
    call_at(env, 4, server.put, Packet(0, 1, 3))
    env.run()
    assert [p.packet_id for p in sink.packets] == [0, 2, 1, 3]
    assert sink.times == [4, 5, 6, 7]


def test_skipping_an_empty_class_starts_its_next_visit_with_full_weight() -> None:
    env = simpy.Environment()
    server = WRRServer(env, 8_000_000_000, [2, 1])
    server.out = sink = Sink(env)
    server.put(Packet(0, 1, 0))
    server.put(Packet(0, 4, 1, flow_id=1))
    server.put(Packet(0, 1, 2, flow_id=1))
    for i in (3, 4):
        call_at(env, 2, server.put, Packet(0, 1, i))
    env.run()
    assert [p.packet_id for p in sink.packets] == [0, 1, 3, 4, 2]
    assert sink.times == [1, 5, 6, 7, 8]


def test_an_idle_interval_does_not_advance_the_visit() -> None:
    env = simpy.Environment()
    server = WRRServer(env, 800, [2, 1])
    server.out = sink = Sink(env)
    server.put(Packet(0, 100, 0))
    env.run(until=10)
    for i, flow in enumerate([0, 0, 1], start=1):
        server.put(Packet(env.now, 100, i, flow_id=flow))
    env.run()
    # The first visit to class 0 still has a single packet left.
    assert [p.packet_id for p in sink.packets] == [0, 1, 3, 2]
    assert sink.times == [to_ns(t) for t in (1, 11, 12, 13)]


@pytest.mark.parametrize("weights", [[], [0], [-1], [1.5], [float("inf")]])
def test_packet_weights_are_positive_integers(weights: list[float]) -> None:
    with pytest.raises(ValueError, match="weight"):
        WRRServer(simpy.Environment(), 800, weights)
