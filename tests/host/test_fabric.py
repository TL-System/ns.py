"""The host card shares one transmit queue across priorities and sources."""

from math import inf

import pytest
import simpy

from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.scheduler.credit import Credit
from ns.scheduler.fifo import FIFOServer
from ns.scheduler.pfc import PFC
from ns.utils.schedule import call_at, seconds, to_ns


def test_pause_leaves_service_alone_and_holds_all_flows_of_one_priority() -> None:
    env = simpy.Environment()
    pfc = PFC(1000, 0, 2000, priority=lambda p: p.src, host_links=True)
    host = Host(env, 8e9, pfc=pfc)
    host.out = sink = PacketSink(env)
    for i, priority in enumerate(["red", "red", "blue", "red"]):
        host.tx.put(Packet(0, 100, i, flow_id=i, src=priority))
    env.step()
    host.pause("red")
    host.pause("red")
    env.run()
    assert sink.arrivals == {0: [seconds(100)], 2: [seconds(200)]}
    host.resume("red")
    assert env.peek() == inf
    host.tx.put(Packet(0, 100, 4, flow_id=4, src="blue"))
    env.run()
    assert sink.arrivals[4] == [seconds(300)]
    host.resume("red")
    env.run()
    assert sink.arrivals[1] == [seconds(400)]
    assert sink.arrivals[3] == [seconds(500)]


def test_same_instant_pause_cancels_the_last_eligible_choice() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    host.out = sink = PacketSink(env)
    host.tx.put(Packet(0, 100, 0))
    call_at(env, 0, host.pause, 0)
    env.step()
    assert env.peek() == inf
    host.resume(0)
    env.run()
    assert sink.arrivals[0] == [seconds(100)]


@pytest.mark.parametrize("enabled", [False, True])
def test_receiving_switch_only_pauses_hosts_with_host_links(enabled: bool) -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    pfc = PFC(2000, 1000, 5000, reverse_delay=seconds(36), host_links=enabled)
    host.out = slow = FIFOServer(env, 2e9, waiting_limit=5, pfc=pfc)
    slow.out = sink = PacketSink(env)
    for i in range(10):
        host.tx.put(Packet(0, 1000, i))
    steps = 0
    departures = []
    while env.peek() != inf:
        before = slow.packets_received
        env.step()
        steps += 1
        if slow.packets_received != before:
            departures.append(to_ns(env.now))
    if enabled:
        assert departures[4] == 10100
        assert slow.packets_dropped == 0
        assert sink.bytes_received[0] == 10000
        assert steps == 2 * 2 * 10 + 8
    else:
        assert departures[4] == 5000
        assert slow.packets_dropped == 2
        assert steps == 2 * 10 + 2 * 8
    assert host.next_packet_id() == 10


def test_credits_block_a_smaller_packet_of_another_flow() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9, credit=Credit(3, 100))
    host.out = sink = PacketSink(env)
    for i, size in enumerate([201, 101, 99]):
        host.tx.put(Packet(0, size, i, flow_id=i))
    assert host.available_credits == 3
    env.step()
    assert host.available_credits == 0
    env.run()
    host.refund(1)
    assert env.peek() == inf
    host.refund(1)
    env.run()
    assert sink.arrivals == {0: [seconds(201)], 1: [seconds(302)]}
    host.refund(1)
    env.run()
    assert sink.arrivals[2] == [seconds(401)]


def test_host_uses_the_returned_units_only_after_reverse_propagation() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9, credit=Credit(2, 100, 2, reverse_delay=seconds(36)))
    host.out = port = FIFOServer(env, 8e9)
    port.out = sink = PacketSink(env)
    for i in range(3):
        host.tx.put(Packet(0, 101, i))
    steps = 0
    while env.peek() != inf:
        env.step()
        steps += 1
    # Each packet occupies two units. The first return arrives at 201 ns.
    assert sink.arrivals[0] == [seconds(t) for t in (202, 403, 604)]
    assert steps == 2 * 2 * 3 + 3
    assert host.available_credits == 2


def test_reject_impossible_host_credit_settings() -> None:
    env = simpy.Environment()
    credit = Credit(2, 100)
    with pytest.raises(ValueError, match="PFC"):
        Host(env, 8e9, credit=credit, pfc=PFC(100, 0, 200))
    host = Host(env, 8e9, credit=credit)
    with pytest.raises(ValueError, match="credit"):
        host.tx.put(Packet(0, 201, 0))
    assert env.peek() == inf
