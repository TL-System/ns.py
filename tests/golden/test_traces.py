"""Replay lossless v0.5.0 runs with distinct arrival times across flows."""

from collections.abc import Generator, Hashable
import json
from pathlib import Path

import networkx as nx
import pytest
import simpy

from ns.flow.cubic import TCPCubic
from ns.flow.flow import Flow
from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.port.port import Port
from ns.port.wire import Wire
from ns.scheduler.drr import DRRServer
from ns.scheduler.sp import SPServer
from ns.scheduler.virtual_clock import VirtualClockServer
from ns.scheduler.wfq import WFQServer
from ns.switch.switch import SimplePacketSwitch
from ns.topos.fattree import build
from ns.topos.utils import generate_fib


class Trace:
    """Record global delivery order before the sink groups packets by flow."""

    def __init__(self, sink: PacketSink) -> None:
        self.sink = sink
        self.order: list[list[Hashable]] = []
        self.arrivals: list[float] = []

    def put(self, packet: Packet) -> None:
        self.order.append([packet.flow_id, packet.packet_id])
        self.arrivals.append(self.sink.env.now)
        self.sink.put(packet)

    def check(self, name: str, **counters: float) -> None:
        expected = json.loads(Path(__file__).with_name(f"{name}.json").read_text())
        assert self.order == expected["order"]
        assert self.arrivals == pytest.approx(expected["arrivals"], rel=0, abs=1e-9)
        assert sum(self.sink.packets_received.values()) == expected["packets"]
        assert sum(self.sink.bytes_received.values()) == expected["bytes"]
        assert counters == expected["counters"]


def test_fifo_chain() -> None:
    env = simpy.Environment()
    source = DistPacketGenerator(env, "src", lambda: 0.00013, lambda: 600, size=2650)
    first = Port(env, 8e6)
    wire = Wire(env, lambda: 0.00075)
    second = Port(env, 4e6)
    trace = Trace(PacketSink(env))
    source.out, first.out, wire.out, second.out = first, wire, second, trace
    env.run()
    trace.check(
        "fifo",
        sent=source.packets_sent,
        propagated=wire.packets_rec,
        dropped=first.packets_dropped + second.packets_dropped,
        resident_bytes=first.byte_size + second.byte_size,
    )


def test_udp_fattree() -> None:
    env = simpy.Environment()
    tree = build(4)
    flows = {i: Flow(i, 20 + i, 34 + i) for i in range(2)}
    for flow in flows.values():
        flow.path = nx.shortest_path(tree, flow.src, flow.dst)
    generate_fib(tree, flows)
    switches = {n: SimplePacketSwitch(env, 4, 8e7, 10) for n in tree}
    for n, switch in switches.items():
        switch.demux.fib = tree.nodes[n]["flow_to_port"]
        for port, neighbor in tree.nodes[n]["port_to_nexthop"].items():
            switch.ports[port].out = switches[neighbor]

    trace = Trace(PacketSink(env))
    for fid, flow in flows.items():
        source = DistPacketGenerator(
            env,
            flow.src,
            lambda: 0.0008,
            lambda: 500,
            initial_delay=fid * 0.000337,
            size=1500,
            flow_id=fid,
        )
        source.out = switches[flow.src]
        switches[flow.dst].demux.ends = {fid: trace}
    env.run()
    ports = [p for switch in switches.values() for p in switch.ports]
    trace.check(
        "udp",
        hops=sum(p.packets_received for p in ports),
        dropped=sum(p.packets_dropped for p in ports)
        + sum(s.demux.packets_dropped for s in switches.values()),
    )


def test_tcp_cubic() -> None:
    env = simpy.Environment()
    sender = TCPPacketGenerator(env, Flow(0, "src", "dst", size=3800), TCPCubic())
    port = Port(env, 8e6)
    data = Wire(env, lambda: 0.001)
    acks = Wire(env, lambda: 0.001)
    sink = TCPSink(env)
    trace = Trace(sink)
    sender.out, port.out, data.out = port, data, trace
    sink.out, acks.out = acks, sender
    env.run()
    trace.check(
        "tcp",
        delivered=sink.bytes_delivered,
        acknowledged=sender.last_ack,
        in_flight=sender.bytes_in_flight,
        acks=acks.packets_rec,
        dropped=port.packets_dropped,
    )


@pytest.mark.parametrize("name", ["sp", "drr", "wfq", "virtual_clock"])
def test_scheduler(name: str) -> None:
    env = simpy.Environment()
    if name == "sp":
        server = SPServer(env, 8e6, [1, 2])
    elif name == "drr":
        server = DRRServer(env, 8e6, [1, 2])
    elif name == "wfq":
        server = WFQServer(env, 8e6, [1, 2])
    else:
        server = VirtualClockServer(env, 8e6, [1 / 5e6, 1 / 3e6])
    trace = Trace(PacketSink(env))
    server.out = trace

    def arrivals() -> Generator[simpy.Event, None, None]:
        """Build two backlogs while the first packet is still in service."""
        packets = [
            (0, 1200),
            (0, 700),
            (1, 950),
            (0, 1930),
            (1, 1480),
            (1, 820),
            (0, 400),
            (1, 1200),
        ]
        for pid, (fid, size) in enumerate(packets):
            yield env.timeout(0.000031)
            server.put(Packet(env.now, size, pid, flow_id=fid))

    env.process(arrivals())
    env.run()
    trace.check(
        name,
        received=server.packets_received,
        waiting_bytes=server.byte_size(0) + server.byte_size(1),
    )
