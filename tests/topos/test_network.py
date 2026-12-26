"""Packet paths through switches and hosts connected from a graph."""

import pytest
import simpy

from ns.demux.fib_demux import FIBDemux
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.scheduler.ecn import ECNRamp
from ns.switch.switch import FairPacketSwitch, SimplePacketSwitch
from ns.utils.schedule import Origin


def test_feedback_can_retrace_a_flow_without_changing_its_id() -> None:
    env = simpy.Environment()
    source, destination = PacketSink(env), PacketSink(env)
    demux = FIBDemux(fib={7: 1, 8: 1}, outs=[source, destination])
    demux.feedback[7] = 0
    data, ack = Packet(0, 100, 0, flow_id=7), Packet(0, 40, 0, flow_id=7)
    ack.ack = 0  # A reply can acknowledge zero bytes after a loss.
    demux.put(data)
    demux.put(ack)
    # A standalone connection may already have a distinct flow ID for ACKs.
    ack.flow_id = 8
    demux.put(ack)
    assert source.bytes_received == {7: 40}
    assert destination.bytes_received == {7: 100, 8: 40}


@pytest.mark.parametrize("server", ["FIFO", "DRR"])
def test_switch_ecn_uses_the_origin_assigned_when_wiring(server: str) -> None:
    env = simpy.Environment()
    ramp = ECNRamp(10, 30, 0.6, 200, seed=19)
    switch = (
        SimplePacketSwitch(env, 1, 8e9, None, ecn=ramp)
        if server == "FIFO"
        else FairPacketSwitch(env, 1, 8e9, None, [1], server, ecn=ramp)
    )
    switch.demux.fib = {0: 0}
    port = switch.ports[0]
    port.origin = Origin(3)
    port.out = PacketSink(env)
    # Reproduce the first eight draws on port 3 in test_ecn's six-process run.
    packets = [Packet(0, 20, i) for i in range(8)]
    for packet in packets:
        packet.uid = packet.packet_id * 6
        switch.put(packet)
        env.run()
    assert [p.packet_id for p in packets if p.ce] == [2, 5, 7]
