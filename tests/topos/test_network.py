"""Packet paths through switches and hosts connected from a graph."""

import simpy

from ns.demux.fib_demux import FIBDemux
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink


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
