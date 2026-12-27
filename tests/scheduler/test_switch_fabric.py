"""Switch admission and the choice of ordinary or controllable egress."""

from collections.abc import Callable
from typing import Any

import pytest
import simpy

from ns.demux.fib_demux import FIBDemux
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.port.monitor import PortMonitor
from ns.port.port import Port
from ns.port.red_port import REDPort
from ns.scheduler.credit import Credit
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer
from ns.scheduler.monitor import ServerMonitor
from ns.scheduler.pfc import PFC
from ns.scheduler.sp import SPServer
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


@pytest.mark.parametrize("kind", ["FIFO", "DRR"])
def test_switch_override_forwards_to_the_current_demux(kind: str) -> None:
    class EvenFIFO(SimplePacketSwitch):
        def put(self, packet: Packet) -> Any:
            return None if packet.packet_id % 2 else super().put(packet)

    class EvenDRR(FairPacketSwitch):
        def put(self, packet: Packet) -> Any:
            return None if packet.packet_id % 2 else super().put(packet)

    env = simpy.Environment()
    switch = (
        EvenFIFO(env, 1, 8e9, 2)
        if kind == "FIFO"
        else EvenDRR(env, 1, 8e9, 2, [1], "DRR")
    )
    sink = PacketSink(env)
    switch.demux = FIBDemux(ends={0: sink})
    assert switch.put(Packet(0, 10, 0)) is not None
    assert switch.put(Packet(0, 20, 1)) is None
    assert sink.bytes_received == {0: 10}


@pytest.mark.parametrize("kind", ["FIFO", "DRR"])
def test_replacement_red_port_sees_every_arrival(kind: str) -> None:
    env = simpy.Environment()
    switch = (
        SimplePacketSwitch(env, 1, 8e9, None, credit=[None])
        if kind == "FIFO"
        else FairPacketSwitch(env, 1, 8e9, None, [1], "DRR")
    )
    switch.demux.fib = {0: 0}
    red = REDPort(env, 0, 2, 1, 1.0, weight_factor=0, zero_downstream_buffer=True)
    switch.egress_ports[0] = red
    red.out = switch.ports[0]
    switch.ports[0].out = sink = PacketSink(env)
    for i in range(4):
        switch.put(Packet(0, 10, i))
    env.run()
    assert (red.packets_received, red.packets_dropped, red.packet_count) == (4, 2, 0)
    assert sink.bytes_received == {0: 20}


@pytest.mark.parametrize("stage_first", [True, False])
@pytest.mark.parametrize("kind", ["FIFO", *SERVERS])
def test_chained_stage_shares_the_switch_buffer(kind: str, stage_first: bool) -> None:
    env = simpy.Environment()
    switch = (
        SimplePacketSwitch(env, 1, 8e9, 2, credit=[None])
        if kind == "FIFO"
        else FairPacketSwitch(env, 1, 8e9, 2, [1], kind)
    )
    switch.demux.fib = {0: 0}
    buffer, scheduler = switch.egress_ports[0], switch.ports[0]
    stage = SPServer(env, 4e9, [1], zero_buffer=True)
    if stage_first:
        stage.zero_downstream_buffer = True
        buffer.out, stage.out, scheduler.out = stage, scheduler, PacketSink(env)
        sink = scheduler.out
    else:
        scheduler.zero_downstream_buffer = True
        scheduler.out, stage.out = stage, PacketSink(env)
        sink = stage.out

    # At 10 bytes, the switch takes 10 ns and the slower stage 20 ns.
    accepted = [switch.put(Packet(0, 10, i)) is not None for i in range(3)]
    assert accepted == [True, True, False]
    env.run(until=seconds(29))
    # The first stage has finished one packet, which still holds its place.
    assert buffer.packet_count == 2 and switch.put(Packet(0, 10, 3)) is None
    env.run(until=seconds(60))
    assert sink.arrivals[0] == [seconds(30), seconds(50)]
    assert (buffer.packet_count, buffer.byte_size) == (0, 0)
    assert (buffer.packets_received, buffer.packets_dropped) == (4, 2)
    # Every place is free again.
    assert [switch.put(Packet(60, 10, i)) is not None for i in (4, 5)] == [True, True]


def test_stage_after_a_plain_fifo_output_shares_the_switch_buffer() -> None:
    env = simpy.Environment()
    switch = SimplePacketSwitch(env, 1, 8e9, 2)
    switch.demux.fib = {0: 0}
    port = switch.ports[0]
    assert isinstance(port, Port)
    stage = SPServer(env, 4e9, [1], zero_buffer=True)
    port.zero_downstream_buffer = True
    port.out, stage.out = stage, PacketSink(env)

    accepted = [switch.put(Packet(0, 10, i)) is not None for i in range(3)]
    assert accepted == [True, True, False]
    with pytest.raises(ValueError, match="while the port is empty"):
        port.zero_downstream_buffer = False
    # The port has sent both packets by 20 ns. The slower stage still holds them.
    env.run(until=seconds(29))
    assert port.packet_count == 2 and switch.put(Packet(0, 10, 3)) is None
    env.run(until=seconds(31))
    assert port.packet_count == 1 and switch.put(Packet(0, 10, 4)) is not None
    env.run()
    assert stage.out.arrivals[0] == [seconds(30), seconds(50), seconds(70)]
    assert (port.packet_count, port.byte_size, port.packets_dropped) == (0, 0, 2)


@pytest.mark.parametrize("return_event", [True, False])
def test_plain_fair_switch_preserves_the_egress_port_hooks(return_event: bool) -> None:
    env = simpy.Environment()
    switch = FairPacketSwitch(env, 1, 8e9, 1, [1], "DRR")
    switch.demux.fib = {0: 0}
    switch.ports[0].out = sink = PacketSink(env)
    seen: list[Packet] = []

    class Tap:
        def put(
            self,
            packet: Packet,
            upstream_update: Callable[[Packet], None],
            upstream_store: Any,
        ) -> simpy.Event | None:
            seen.append(packet)
            event = switch.ports[0].put(packet, upstream_update, upstream_store)
            return event if return_event else None

    switch.egress_ports[0].out = Tap()
    packet = Packet(0, 100, 0)
    assert switch.put(packet) is not None
    assert seen == [packet]
    assert switch.egress_ports[0].packet_count == 1
    env.run()
    assert switch.egress_ports[0].packet_count == 0
    assert sink.bytes_received == {0: 100}


@pytest.mark.parametrize("kind", ["FIFO", *SERVERS])
def test_scheduler_enforces_switch_capacity_through_the_departure_ns(kind: str) -> None:
    env = simpy.Environment()
    switch = (
        SimplePacketSwitch(env, 1, 8e9, 2, credit=[None])
        if kind == "FIFO"
        else FairPacketSwitch(env, 1, 8e9, 2, [1], kind)
    )
    switch.demux.fib = {0: 0}
    port = switch.ports[0]
    port.out = sink = PacketSink(env)
    resident = PortMonitor(env, switch.egress_ports[0], lambda: seconds(5))
    waiting = ServerMonitor(env, port, lambda: seconds(5))
    assert port.put(Packet(0, 10, 0)) is not None
    assert switch.put(Packet(0, 20, 1)) is not None
    env.run(until=seconds(10))
    assert resident.sizes == [2] and resident.sizes_byte == [30]
    assert waiting.sizes[0] == [1] and waiting.byte_sizes[0] == [20]
    assert port.put(Packet(env.now, 1, 2)) is None
    while env.peek() == env.now:
        env.step()  # The first packet departs but still counts for admission.
    assert switch.egress_ports[0].packet_count == 1
    assert switch.put(Packet(env.now, 1, 3)) is None
    env.run(until=seconds(11))
    assert switch.egress_ports[0].put(Packet(env.now, 1, 4)) is not None
    env.run(until=seconds(36))
    assert sink.arrivals[0] == [seconds(t) for t in (10, 30, 31)]
    assert resident.sizes[-1] == resident.sizes_byte[-1] == 0
    assert switch.egress_ports[0].packets_dropped == 2


def test_full_fair_switch_reports_a_lost_link_credit() -> None:
    env = simpy.Environment()
    sender = FIFOServer(env, 8e9, credit=Credit(1, 100))
    sender.out = switch = FairPacketSwitch(env, 1, 8e9, 0, [1], "DRR")
    switch.demux.fib = {0: 0}
    sender.put(Packet(0, 100, 0))
    with pytest.raises(ValueError, match="credits"):
        env.run()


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
