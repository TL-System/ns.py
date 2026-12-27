"""ECN decisions visible to data receivers, ACK senders and upstream queues."""

from fractions import Fraction

import pytest
import simpy

from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer
from ns.switch.fair import SERVERS
from ns.utils.schedule import Origin, call_at, seconds


@pytest.mark.parametrize("kind", ["FIFO", *SERVERS])
def test_step_counts_all_waiters_and_replaces_the_packet_limit(kind: str) -> None:
    env = simpy.Environment()
    step = ECNRamp(100, 100, 1, 110)
    server = (
        FIFOServer(env, 8e9, waiting_limit=1, ecn=step)
        if kind == "FIFO"
        else SERVERS[kind](env, 8e9, [1, 1], waiting_limit=1, ecn=step)
    )
    server.out = sink = PacketSink(env)
    first = Packet(0, 90, 0)
    assert server.put(first) is not None
    env.run(until=seconds(1))
    assert server.packet_in_service() is first
    data = Packet(env.now, 60, 1)
    ack = Packet(env.now, 40, 2, flow_id=1)
    ack.ack = 0
    marked = Packet(env.now, 10, 3, flow_id=1)
    dropped = Packet(env.now, 1, 4)
    for packet in (data, ack, marked):
        assert server.put(packet) is not None
    assert server.put(dropped) is None
    assert not any(p.ce for p in (first, data, ack, dropped))
    assert marked.ce and not marked.ect
    env.run()
    assert server.packets_dropped == 1
    assert sink.bytes_received == {0: 150, 1: 50}


def test_fifo_orders_frames_and_preserves_marks_across_links() -> None:
    env = simpy.Environment()
    first = FIFOServer(env, 8e9, ecn=ECNRamp(100, 100, 1, 200))
    first.out = second = FIFOServer(env, 8e9, ecn=ECNRamp(200, 200, 1, 200))
    second.out = sink = PacketSink(env)
    packets = [Packet(0, size, i) for i, size in enumerate([70, 30, 50])]
    for packet in packets:
        first.put(packet)
    steps = 0
    while env.peek() != float("inf"):
        env.step()
        steps += 1
    assert [p.ce for p in packets] == [False, True, True]
    assert sink.packet_sizes[0] == [70, 30, 50]
    assert sink.arrivals[0] == [seconds(t) for t in (140, 170, 220)]
    assert steps == 2 * 2 * len(packets)


@pytest.mark.parametrize("node,expected", [(3, 323), (4, 298)])
def test_ramp_matches_days_seeded_share(node: int, expected: int) -> None:
    # Days scalar aqm.csv, seed 19, one flow with six processes. Each arrival
    # sees an empty queue and a marking probability of exactly 3/10.
    env = simpy.Environment()
    ramp = ECNRamp(10, 30, 0.6, 200, seed=19)
    assert ramp.pmax == Fraction(3, 5)
    server = FIFOServer(env, 8e9, origin=Origin(node), ecn=ramp)
    server.out = PacketSink(env)
    packets = []
    for i in range(1000):
        packet = Packet(0, 20, i)
        packet.uid = i * 6
        packets.append(packet)
        call_at(env, 50 * i, server.put, packet)
    env.run()
    assert sum(p.ce for p in packets) == expected


def marks_per_round(hosts: bool) -> list[list[bool]]:
    """Four senders each put packet i at one instant into a half-full ramp."""
    env = simpy.Environment()
    port = FIFOServer(env, 8e9, ecn=ECNRamp(1, 1000, 0.5, 10**6, seed=3))
    port.out = PacketSink(env)
    senders = [Host(env, 8e12) for _ in range(4)]
    rounds = []
    for i in range(200):
        packets = [Packet(0, 100, i, flow_id=flow) for flow in range(4)]
        for host, packet in zip(senders, packets, strict=True):
            if hosts:
                packet.uid = host.next_packet_id()
            call_at(env, 1000 * i, port.put, packet)
        rounds.append(packets)
    env.run()
    return [[packet.ce for packet in packets] for packets in rounds]


@pytest.mark.parametrize("hosts", [False, True])
def test_marks_repeat_in_a_second_run_and_differ_between_flows(hosts: bool) -> None:
    first = marks_per_round(hosts)
    assert marks_per_round(hosts) == first
    flows = list(zip(*first, strict=True))
    assert all(any(flow) and not all(flow) for flow in flows)
    # Equal draws would mark a deeper arrival whenever they mark a shallower one.
    assert any(a and not b for a, b in zip(flows[1], flows[3], strict=True))


@pytest.mark.parametrize(
    "low,high,pmax,capacity",
    [
        (0, 2, 1, 3),
        (2, 1, 1, 3),
        (1, 4, 1, 3),
        (1, 2, 0, 3),
        (1, 2, 1.1, 3),
        (2, 2, 0.5, 3),
    ],
)
def test_invalid_ramp(low: int, high: int, pmax: float, capacity: int) -> None:
    with pytest.raises(ValueError, match="kmin|pmax"):
        ECNRamp(low, high, pmax, capacity)


def test_invalid_class_cannot_leave_a_mark() -> None:
    server = SERVERS["DRR"](simpy.Environment(), 8e9, [1], ecn=ECNRamp(1, 1, 1, 100))
    invalid = Packet(0, 100, 0, flow_id=1)
    with pytest.raises(ValueError, match="class"):
        server.put(invalid)
    assert not invalid.ce
    assert server.total_packets() == 0
