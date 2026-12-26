"""ECN decisions visible to data receivers, ACK senders and upstream queues."""

from fractions import Fraction

import pytest
import simpy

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
@pytest.mark.parametrize("use_uid", [False, True])
def test_ramp_matches_days_seeded_share(node: int, expected: int, use_uid: bool) -> None:
    # Days scalar aqm.csv, seed 19, one flow with six processes. Each arrival
    # sees an empty queue and a marking probability of exactly 3/10.
    env = simpy.Environment()
    ramp = ECNRamp(10, 30, 0.6, 200, seed=19)
    assert ramp.pmax == Fraction(3, 5)
    server = FIFOServer(env, 8e9, origin=Origin(node), ecn=ramp)
    server.out = PacketSink(env)
    packets = []
    for i in range(1000):
        packet = Packet(0, 20, i if use_uid else i * 6)
        if use_uid:
            packet.uid = i * 6
        packets.append(packet)
        call_at(env, 50 * i, server.put, packet)
    env.run()
    assert sum(p.ce for p in packets) == expected


@pytest.mark.parametrize(
    "low,high,pmax,capacity",
    [(0, 2, 1, 3), (2, 1, 1, 3), (1, 4, 1, 3), (1, 2, 0, 3),
     (1, 2, 1.1, 3), (2, 2, 0.5, 3)],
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
