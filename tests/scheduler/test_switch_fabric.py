"""Switch admission and the choice of ordinary or controllable egress."""

from collections.abc import Callable
from typing import Any

import pytest
import simpy

from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.port.port import Port
from ns.scheduler.credit import Credit
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer
from ns.scheduler.pfc import PFC
from ns.switch.fair import SERVERS, FairPacketSwitch
from ns.switch.switch import SimplePacketSwitch
from ns.utils.schedule import seconds


def test_simple_switch_maintains_the_one_event_default() -> None:
    env = simpy.Environment()
    switch = SimplePacketSwitch(env, 1, 8e9, 2)
    assert isinstance(switch.ports[0], Port)
    switch.ports[0].out = sink = PacketSink(env)
    switch.demux.fib = {0: 0}
    switch.put(Packet(0, 100, 1))
    env.step()
    assert sink.bytes_received == {0: 100}


def test_plain_fair_switch_preserves_the_egress_port_hooks() -> None:
    env = simpy.Environment()
    switch = FairPacketSwitch(env, 1, 8e9, 1, [1], "DRR")
    switch.demux.fib = {0: 0}
    switch.ports[0].out = sink = PacketSink(env)
    seen: list[Packet] = []

    class Tap:
        def put(
            self, packet: Packet, upstream_update: Callable[[Packet], None],
            upstream_store: Any,
        ) -> simpy.Event | None:
            seen.append(packet)
            return switch.ports[0].put(packet, upstream_update, upstream_store)

    switch.egress_ports[0].out = Tap()
    packet = Packet(0, 100, 0)
    assert switch.put(packet) is not None
    assert seen == [packet]
    assert switch.egress_ports[0].packet_count == 1
    env.run()
    assert switch.egress_ports[0].packet_count == 0
    assert sink.bytes_received == {0: 100}


@pytest.mark.parametrize("kind", ["FIFO", *SERVERS])
def test_ecn_rejection_does_not_reserve_a_buffer_slot(kind: str) -> None:
    env = simpy.Environment()
    ramp = ECNRamp(100, 100, 1, 200)
    switch = (
        SimplePacketSwitch(env, 1, 8e9, 2, ecn=ramp)
        if kind == "FIFO"
        else FairPacketSwitch(env, 1, 8e9, 2, [1], kind, ecn=ramp)
    )
    switch.demux.fib = {0: 0}
    switch.ports[0].out = sink = PacketSink(env)
    if kind == "FIFO":
        assert isinstance(switch.ports[0], FIFOServer)
    assert switch.put(Packet(0, 201, 0)) is None
    first, second = Packet(0, 100, 1), Packet(0, 70, 2)
    assert switch.put(first) is not None
    assert switch.put(second) is not None
    assert first.ce and second.ce
    env.run(until=seconds(20))
    # The resident limit still counts the packet in service.
    assert switch.put(Packet(env.now, 1, 3)) is None
    assert switch.egress_ports[0].byte_size == 170
    env.run()
    assert switch.egress_ports[0].packets_dropped == 2
    assert switch.egress_ports[0].packet_count == 0
    assert sink.bytes_received[0] == 170


def test_fifo_switch_passes_a_pause_back_through_the_demux() -> None:
    env = simpy.Environment()
    pfc = PFC(1000, 0, 5000)
    first = SimplePacketSwitch(env, 1, 8e9, 10, pfc=pfc)
    second = FairPacketSwitch(env, 1, 2e9, 10, [1], "WRR", pfc=pfc)
    first.ports[0].out = second
    second.ports[0].out = sink = PacketSink(env)
    first.demux.fib = second.demux.fib = {0: 0}
    for i in range(4):
        first.put(Packet(0, 1000, i))
    env.run(until=seconds(4500))
    assert second.ports[0].packets_received == 3
    env.run()
    assert sink.bytes_received[0] == 4000


def test_switch_ports_have_separate_credit_pools() -> None:
    env = simpy.Environment()
    switch = SimplePacketSwitch(env, 2, 8e9, 10, credit=Credit(1, 100))
    switch.demux.fib = {0: 0, 1: 1}
    receiver = FairPacketSwitch(env, 1, 4e9, 10, [1, 1], "DRR")
    receiver.demux.fib = {0: 0, 1: 0}
    receiver.ports[0].out = sink = PacketSink(env)
    for port in switch.ports:
        assert isinstance(port, FIFOServer)
        port.out = receiver
    for i in range(4):
        switch.put(Packet(0, 100, i, flow_id=i % 2))
    env.run(until=seconds(101))
    assert receiver.ports[0].packets_received == 2
    env.run()
    assert sink.bytes_received == {0: 200, 1: 200}


def test_switch_credit_ends_at_host_facing_ports() -> None:
    env = simpy.Environment()
    credit = Credit(1, 100)
    start = SimplePacketSwitch(env, 1, 8e9, 6, credit=credit)
    middle = SimplePacketSwitch(env, 2, 8e9, 6, credit=[None, credit])
    end = SimplePacketSwitch(env, 1, 8e9, 6, credit=[None])
    start.demux.fib = end.demux.fib = {0: 0, 1: 0}
    middle.demux.fib = {0: 0, 1: 1}
    start.ports[0].out = middle
    middle.ports[0].out = end.ports[0].out = sink = PacketSink(env)
    middle.ports[1].out = end
    for i in range(6):
        start.put(Packet(0, 100, i, flow_id=i % 2))
    env.run()
    assert sink.bytes_received == {0: 300, 1: 300}
