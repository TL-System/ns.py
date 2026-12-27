"""Whole-packet credit reservations, coalesced returns and wakeups."""

from math import inf

import pytest
import simpy

from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.port.wire import Wire
from ns.scheduler.credit import Credit
from ns.scheduler.fifo import FIFOServer
from ns.scheduler.sp import SPServer
from ns.switch.fair import SERVERS
from ns.switch.switch import SimplePacketSwitch
from ns.utils.schedule import seconds, to_ns


@pytest.mark.parametrize("kind", ["FIFO", *SERVERS])
def test_no_smaller_packet_bypasses_an_unaffordable_head(kind: str) -> None:
    env = simpy.Environment()
    credit = Credit(initial_credits=3, unit_bytes=100)
    port = (
        FIFOServer(env, 8e9, credit=credit)
        if kind == "FIFO"
        else SERVERS[kind](env, 8e9, [1], credit=credit)
    )
    # Model a receiver that returns one unit at a time.
    port.out = sink = PacketSink(env)
    for i, size in enumerate((201, 101, 99)):
        port.put(Packet(0, size, i))
    assert port.available_credits == 3
    env.step()
    assert port.available_credits == 0
    env.run()
    assert sink.packet_sizes[0] == [201]
    port.refund(1)
    assert env.peek() == inf
    port.refund(1)
    env.run()
    assert sink.packet_sizes[0] == [201, 101]
    assert env.peek() == inf
    port.refund(1)
    env.run()
    assert sink.packet_sizes[0] == [201, 101, 99]
    assert sink.arrivals[0] == [seconds(t) for t in (201, 302, 401)]


def test_return_at_service_coalesces_units_and_flushes_on_drain() -> None:
    env = simpy.Environment()
    credit = Credit(3, 100, coalesce_units=2, reverse_delay=seconds(36))
    fast = FIFOServer(env, 8e9, credit=credit)
    fast.out = slow = FIFOServer(env, 1e9)
    slow.out = sink = PacketSink(env)
    for i in range(6):
        fast.put(Packet(0, 100, i))
    returns = []
    steps = peak = 0
    while env.peek() != inf:
        before = fast.available_credits
        env.step()
        steps += 1
        peak = max(peak, slow.byte_size(0))
        change = fast.available_credits - before
        if change > 0:
            returns.append((to_ns(env.now), change))
    # First arrival starts service at 100 ns. The reverse frame takes
    # 64 ns at 8 Gb/s plus 36 ns propagation. The final unit travels alone.
    assert returns == [(200, 1), (1800, 2), (3400, 2), (4200, 1)]
    assert steps == 2 * 2 * 6 + len(returns)
    assert peak == 300
    assert fast.available_credits == 3
    assert sink.bytes_received[0] == 600


def test_a_same_instant_higher_priority_can_block_the_pending_choice() -> None:
    env = simpy.Environment()
    port = SPServer(env, 8e9, [1, 2], credit=Credit(3, 100))
    port.out = sink = PacketSink(env)
    port.put(Packet(0, 200, 0))
    env.run()
    port.put(Packet(0, 100, 1))
    port.put(Packet(0, 200, 2, flow_id=1))
    assert env.peek() == inf
    port.refund(2)
    env.run()
    assert sink.arrivals[1] == [seconds(400)]
    assert sink.arrivals[0] == [seconds(200), seconds(500)]


@pytest.mark.parametrize("kind", ["DRR", "WRR"])
def test_preview_does_not_spend_a_scheduler_grant(kind: str) -> None:
    env = simpy.Environment()
    port = SERVERS[kind](env, 8e9, [2, 1], credit=Credit(2, 750))
    port.out = sink = PacketSink(env)
    for i in range(6):
        port.put(Packet(0, 1500, i, flow_id=i % 2))
    for i in range(6):
        env.run()
        assert sink.packets_received[0] + sink.packets_received[1] == i + 1
        port.refund(1)
        assert env.peek() == inf
        port.refund(1)
    assert sink.arrivals[0] == [seconds(t) for t in (1500, 3000, 6000)]
    assert sink.arrivals[1] == [seconds(t) for t in (4500, 7500, 9000)]


def test_two_links_share_a_receiver_but_return_units_separately() -> None:
    env = simpy.Environment()
    credit = Credit(2, 100, coalesce_units=2)
    senders = [FIFOServer(env, 8e9, credit=credit) for _ in range(2)]
    receiver = FIFOServer(env, 1e9)
    receiver.out = sink = PacketSink(env)
    for flow, port in enumerate(senders):
        port.out = receiver
        for i in range(5):
            port.put(Packet(0, 90, i, flow_id=flow))
    while env.peek() != inf:
        env.step()
        for flow in range(2):
            assert receiver.byte_size(flow) <= 200
    assert [port.available_credits for port in senders] == [2, 2]
    assert sink.bytes_received == {0: 450, 1: 450}


@pytest.mark.parametrize(
    "initial,unit,coalesce",
    [(0, 1, 1), (1, 0, 1), (1, 1, 0), (1, 1, 2)],
)
def test_invalid_credits(initial: int, unit: int, coalesce: int) -> None:
    with pytest.raises(ValueError, match="credit|unit"):
        Credit(initial, unit, coalesce)


def test_reject_a_packet_that_could_never_fit() -> None:
    port = FIFOServer(simpy.Environment(), 8e9, credit=Credit(2, 100))
    with pytest.raises(ValueError, match="credit"):
        port.put(Packet(0, 201, 0))
    assert port.total_packets() == 0


def test_credit_return_counts_rounded_units_across_a_batch() -> None:
    env = simpy.Environment()
    fast = FIFOServer(env, 8e9, credit=Credit(6, 100, 3))
    fast.out = slow = FIFOServer(env, 1e9)
    slow.out = PacketSink(env)
    for i, size in enumerate((101, 99, 101, 100)):
        fast.put(Packet(0, size, i))
    refunds = []
    while env.peek() != inf:
        before = fast.available_credits
        env.step()
        if fast.available_credits > before:
            refunds.append(fast.available_credits - before)
    assert refunds == [2, 3, 1]
    assert fast.available_credits == 6


def test_zero_byte_packet_does_not_trigger_a_credit_return() -> None:
    env = simpy.Environment()
    source = FIFOServer(env, 8e9, credit=Credit(1, 100))
    source.out = receiver = FIFOServer(env, 1e9)
    receiver.out = sink = PacketSink(env)
    source.put(Packet(0, 0, 0))
    env.run()
    assert sink.arrivals[0] == [0]
    assert env.now == 0


@pytest.mark.parametrize("lossy", ["queue", "resident buffer", "wire"])
def test_a_lost_packet_on_a_credited_link_is_an_error(lossy: str) -> None:
    """Its credits could never return, so the run would just end early."""
    env = simpy.Environment()
    fast = FIFOServer(env, 8e9, credit=Credit(8, 1000))
    if lossy == "queue":
        fast.out = last = FIFOServer(env, 1e9, waiting_limit=4)
    elif lossy == "resident buffer":
        fast.out = switch = SimplePacketSwitch(env, 1, 1e9, 4, credit=[None])
        switch.demux.fib, last = {0: 0}, switch.ports[0]
    else:
        fast.out = last = Wire(env, lambda: 0, loss_dist=lambda packet_id: 1)
    last.out = PacketSink(env)
    for i in range(20):
        fast.put(Packet(0, 1000, i))
    with pytest.raises(ValueError, match="credits"):
        env.run()
