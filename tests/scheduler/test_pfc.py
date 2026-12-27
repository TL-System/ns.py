"""Priority flow control at a nonpreemptive egress."""

from math import inf
from random import Random

import pytest
import simpy

from ns.demux.fib_demux import FIBDemux
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.scheduler.base import Scheduler
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer
from ns.scheduler.pfc import PFC
from ns.switch.fair import SERVERS
from ns.utils.schedule import call_at, seconds, to_ns


class Sink:
    def __init__(self, env: simpy.Environment) -> None:
        self.env = env
        self.received: list[tuple[int, int]] = []

    def put(self, packet: Packet) -> None:
        self.received.append((packet.packet_id, to_ns(self.env.now)))


def server(env: simpy.Environment, kind: str, pfc: PFC | None = None) -> Scheduler:
    if kind == "FIFO":
        return FIFOServer(env, 8e9, pfc=pfc)
    return SERVERS[kind](env, 8e9, [1, 1], pfc=pfc)


@pytest.mark.parametrize("kind", ["FIFO", *SERVERS])
def test_two_receivers_pause_one_class_during_service(kind: str) -> None:
    env = simpy.Environment()
    port = server(env, kind)
    port.out = sink = Sink(env)
    port.put(Packet(0, 100, 0))
    env.step()
    port.pause(0)
    port.pause(0)
    for i, flow in enumerate([0, 1, 0, 1], 1):
        port.put(Packet(0, 100, i, flow_id=flow))
    env.run()
    assert sink.received == [(0, 100), (2, 200), (4, 300)]
    assert port.byte_size(0) == 200
    port.resume(0)
    assert env.peek() == inf
    port.resume(0)
    env.run()
    assert sink.received[-2:] == [(1, 400), (3, 500)]


@pytest.mark.parametrize("kind", ["FIFO", *SERVERS])
def test_pause_can_skip_one_priority_within_a_scheduling_class(kind: str) -> None:
    env = simpy.Environment()
    # Both flows use scheduling class zero. Their PFC priorities differ.
    pfc = PFC(200, 100, 500, priority=lambda p: p.src)
    port = server(env, kind, pfc)
    port.out = sink = Sink(env)
    for i, priority in enumerate(["red", "blue", "red"]):
        port.put(Packet(0, 100, i, src=priority))
    # The arrival-phase PAUSE changes a service choice already requested.
    call_at(env, 0, port.pause, "red")
    env.run()
    assert sink.received == [(1, 100)]
    assert port.size(0) == 2
    port.resume("red")
    env.run()
    assert sink.received == [(1, 100), (0, 200), (2, 300)]


@pytest.mark.parametrize("kind", ["FIFO", *SERVERS])
def test_stopped_queue_waits_for_an_eligible_class(kind: str) -> None:
    env = simpy.Environment()
    port = server(env, kind)
    port.out = sink = Sink(env)
    port.pause(0)
    port.put(Packet(0, 100, 0))
    assert env.peek() == inf
    port.put(Packet(0, 100, 1, flow_id=1))
    port.pause(1)
    assert env.peek() == inf
    env.run()
    assert not sink.received
    port.resume(1)
    env.run()
    assert sink.received == [(1, 100)]
    port.resume(0)
    env.run()
    assert sink.received == [(1, 100), (0, 200)]


@pytest.mark.parametrize("controlled", [False, True])
def test_fast_link_feeding_a_slow_link(controlled: bool) -> None:
    env = simpy.Environment()
    fast = FIFOServer(env, 8e9)
    pfc = PFC(2000, 1000, 5000, reverse_delay=seconds(36)) if controlled else None
    fast.out = slow = FIFOServer(env, 2e9, waiting_limit=5, pfc=pfc)
    slow.out = sink = PacketSink(env)
    for i in range(10):
        fast.put(Packet(0, 1000, i))
    steps = 0
    departures = []
    while env.peek() != inf:
        received = slow.packets_received
        env.step()
        steps += 1
        if slow.packets_received != received:
            departures.append(to_ns(env.now))
    if controlled:
        # 64 bytes at 8 Gb/s take 64 ns. With 36 ns propagation, PAUSE
        # arrives at 3,100 ns and RESUME at 9,100 ns. Packet four finishes.
        assert departures == [
            1000,
            2000,
            3000,
            4000,
            10100,
            11100,
            18100,
            19100,
            26100,
            27100,
        ]
        assert slow.packets_dropped == 0
        assert sink.bytes_received[0] == 10000
        assert steps == 2 * 2 * 10 + 4 * 2  # Four PAUSE/RESUME pairs.
    else:
        assert slow.packets_dropped > 0
        assert sink.bytes_received[0] < 10000


def test_monitor_is_per_input_and_priority_and_vetoes_before_marking() -> None:
    env = simpy.Environment()
    pfc = PFC([100, 0], [0, 0], [100, 0])
    slow = FIFOServer(env, 8e9, pfc=pfc, ecn=ECNRamp(300, 300, 1, 500))
    slow.out = sink = Sink(env)
    slow.pause(0)
    slow.pause(1)
    left, right = FIFOServer(env, 8e9), FIFOServer(env, 8e9)
    left.out = right.out = slow
    left.put(Packet(0, 100, 0))
    right.put(Packet(0, 100, 1))
    # Already transmitting at XOFF. Its arrival would meet the ECN step.
    rejected = Packet(0, 100, 2)
    left.put(rejected)
    left.put(Packet(0, 100, 3, flow_id=1))
    env.run()
    assert slow.packets_dropped == 1
    assert not rejected.ce
    assert (slow.size(0), slow.size(1)) == (2, 1)
    slow.resume(1)
    slow.resume(0)
    env.run()
    assert [i for i, _ in sink.received] == [0, 1, 3]


@pytest.mark.parametrize(
    "xoff,xon,capacity", [(100, 100, 200), (100, 101, 200), (100, 0, 99), (5, -1, 5)]
)
def test_invalid_thresholds(xoff: int, xon: int, capacity: int) -> None:
    with pytest.raises(ValueError, match="xon.*xoff.*buffer_capacity"):
        PFC(xoff, xon, capacity)


@pytest.mark.parametrize(
    "kind,weights,sizes,expected",
    [
        ("DRR", [1, 1], [500, 1300, 500, 1500, 500, 1200], [0, 3, 4, 1, 2, 5]),
        ("WRR", [2, 1], [500] * 6, [0, 3, 1, 2, 4, 5]),
    ],
)
def test_round_robin_after_a_pause(
    kind: str,
    weights: list[int],
    sizes: list[int],
    expected: list[int],
) -> None:
    env = simpy.Environment()
    port = SERVERS[kind](env, 8e9, weights)
    port.out = sink = Sink(env)
    for i, size in enumerate(sizes):
        port.put(Packet(0, size, i, flow_id=i // 3))
    # DRR keeps class zero's 1,000 remaining bytes. WRR ends its visit
    # on moving past the paused class, so the next visit gets two packets.
    call_at(env, 200, port.pause, 0)
    call_at(env, 2200 if kind == "DRR" else 900, port.resume, 0)
    env.run()
    assert [i for i, _ in sink.received] == expected


def test_pause_blocks_a_peer_to_a_free_output_but_not_another_priority() -> None:

    env = simpy.Environment()
    pfc = PFC(1000, 0, 5000, priority=lambda p: int(p.flow_id == 2))
    upstream = FIFOServer(env, 8e9, pfc=pfc)
    blocked = FIFOServer(env, 8e9, pfc=pfc)
    blocked.pause(0)
    blocked.out = Sink(env)
    free = Sink(env)
    upstream.out = FIBDemux(ends={0: blocked, 1: free, 2: free})
    for i, flow in enumerate([0, 0, 1, 2]):
        upstream.put(Packet(0, 1000, i, flow_id=flow))
    env.run()
    assert free.received == [(3, 3000)]
    assert upstream.size(1) == 1
    blocked.resume(0)
    env.run()
    assert free.received == [(3, 3000), (2, 5064)]


@pytest.mark.parametrize("seed", range(5))
def test_fractional_sizes_leave_no_remainder_that_blocks_resume(seed: int) -> None:
    """Exponential sizes, as in examples/mm1.py, must still drain to exactly zero."""
    env = simpy.Environment()
    draw = Random(seed)
    pfc = PFC(xoff=3000, xon=0, buffer_capacity=40000)
    fast, slow = FIFOServer(env, 8e9, pfc=pfc), FIFOServer(env, 2e9, pfc=pfc)
    fast.out, slow.out = slow, (sink := Sink(env))
    for i in range(200):
        fast.put(Packet(0, draw.expovariate(1 / 500), i))
    env.run()
    assert [packet for packet, _ in sink.received] == list(range(200))


def test_mapped_classes_need_a_priority_that_the_sender_can_apply() -> None:
    """Without it the receiver would pause class 0 and the sender flow 0."""
    env = simpy.Environment()

    def by_parity(packet: Packet) -> int:
        return packet.packet_id % 2

    with pytest.raises(ValueError, match="priority="):
        SERVERS["DRR"](
            env, 8e9, [1, 1], flow_classes=by_parity, pfc=PFC(3000, 1000, 9000)
        )
    SERVERS["DRR"](
        env,
        8e9,
        [1, 1],
        flow_classes=by_parity,
        pfc=PFC(3000, 1000, 9000, priority=by_parity),
    )
