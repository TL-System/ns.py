"""Unreliable DCQCN data and congestion notification packets on a shared card."""

import simpy

from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer
from ns.utils.schedule import seconds


def test_cnp_precedes_queued_data_and_cannot_be_marked() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    host.out = queue = FIFOServer(env, 8e9, ecn=ECNRamp(1, 1, 1, 1024))
    queue.out = sink = PacketSink(env)
    data = Packet(0, 100, 0, flow_id=0)
    cnp = Packet(0, 64, 1, flow_id=1)
    cnp.kind = "dcqcn_cnp"
    host.tx.put(data)
    host.tx.put(cnp)
    env.run()
    assert sink.arrivals[1] == [seconds(128)]
    assert sink.arrivals[0] == [seconds(264)]
    assert data.ce and not cnp.ce
