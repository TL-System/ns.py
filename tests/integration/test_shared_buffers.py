"""Send every transport through switch outputs whose stages share one buffer.

A switch output can have extra stages before and after its scheduler. With
`zero_downstream_buffer` and `zero_buffer` all of them share the switch's buffer:
a packet takes its place once, on admission, and gives it back when the last
stage has sent its last bit. These tests count the packets on their own, from
what enters the buffer and what leaves the last stage, and compare.
"""

from collections.abc import Callable
from typing import Any

import networkx as nx
import pytest
import simpy

from ns.collectives import ring_all_reduce
from ns.collectives.runner import Collective
from ns.flow.cc import CongestionControl, TCPReno
from ns.flow.cubic import TCPCubic
from ns.flow.dcqcn import DCQCN
from ns.flow.dctcp import DCTCP
from ns.flow.flow import Flow
from ns.flow.hpcc import HPCC
from ns.flow.swift import Swift
from ns.packet.constant import ConstantSource
from ns.packet.dcqcn_source import DCQCNSink, DCQCNSource
from ns.packet.packet import Packet
from ns.packet.roce_generator import RoCEPacketGenerator, SelectiveRoCE
from ns.packet.roce_sink import RoCESink, SelectiveRoCESink, SwiftSink
from ns.packet.sink import PacketSink
from ns.packet.swift import SwiftRoCE
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.port.port import PortStats
from ns.scheduler.base import Scheduler
from ns.scheduler.sp import SPServer
from ns.scheduler.wfq import WFQServer
from ns.shaper.token_bucket import TokenBucketShaper
from ns.topos.network import Network
from ns.utils.schedule import to_ns

# At this rate a byte takes one nanosecond.
RATE = 8e9
LIMIT = 6
SIZE = 30_000
RTO = 60e-6


class Census:
    """Count the packets between the buffer's entrance and the last stage's exit."""

    def __init__(self, buffer: PortStats, last: Any) -> None:
        self.buffer = buffer
        self.inside: dict[int, Packet] = {}
        self.dropped = 0

        # When packets left. One that leaves in the nanosecond of an arrival
        # still takes up its space for that arrival.
        self.exits: list[int] = []

        self.enter, self.out = buffer.put, last.out
        setattr(buffer, "put", self.arrive)
        last.out = self

    def arrive(self, packet: Packet) -> Any:
        """Predict a drop, then let the packet in."""
        now = to_ns(self.buffer.env.now)
        full = len(self.inside) + self.exits.count(now) >= LIMIT
        self.inside[id(packet)] = packet
        result = self.enter(packet)
        assert (result is None) == full
        if full:
            self.dropped += 1
            del self.inside[id(packet)]
        self.compare()
        return result

    def put(self, packet: Packet) -> Any:
        """The last stage sends a packet, and by now has given its place back."""
        self.exits.append(to_ns(self.buffer.env.now))
        del self.inside[id(packet)]
        self.compare()
        return self.out.put(packet)

    def compare(self) -> None:
        assert self.buffer.packet_count == len(self.inside)
        assert self.buffer.byte_size == sum(p.size for p in self.inside.values())


def build(env: simpy.Environment, before: bool, after: bool) -> tuple[Network, list[Census]]:
    """Join two switches with two hosts each, and extend every switch output."""
    graph = nx.Graph([("s", "t"), ("a", "s"), ("b", "s"), ("c", "t"), ("d", "t")])
    nx.set_node_attributes(graph, {n: "switch" if n in "st" else "host" for n in graph}, "type")
    net = Network(
        env,
        graph,
        rate=RATE,
        delay=200e-9,
        buffer_size=LIMIT,
        server="DRR",
        weights=[1, 2],
        flow_classes=in_two_classes,
        telemetry=True,  # for HPCC
    )

    outputs: list[Census] = []
    for (node, neighbor), port in net.ports.items():
        if node not in net.switches:
            continue
        assert isinstance(port, Scheduler)
        buffer = net.switches[node].egress_ports[net.port_numbers[node, neighbor]]
        last: Any = port

        # Each stage picks packets in an order of its own.
        if before:
            first = SPServer(
                env, 2 * RATE, [1, 2], in_two_classes, zero_buffer=True, zero_downstream_buffer=True
            )
            buffer.out, first.out = first, port

        # The slowest stage comes last, so packets pile up behind the switch.
        if after:
            shaper = TokenBucketShaper(
                env, RATE, 3000, zero_buffer=True, zero_downstream_buffer=True
            )
            last = WFQServer(env, RATE / 2, [1, 3], in_two_classes, zero_buffer=True)
            port.zero_downstream_buffer = True
            port.out, shaper.out, last.out = shaper, last, net.wires[node, neighbor]
        outputs.append(Census(buffer, last))
    return net, outputs


def in_two_classes(packet: Packet) -> int:
    assert isinstance(packet.flow_id, int)
    return packet.flow_id % 2


# Each function below starts a flow and returns a test for "all data arrived".
Finished = Callable[[], bool]


def tcp(cc: type[CongestionControl]) -> Callable[[Network, Flow], Finished]:
    def start(net: Network, flow: Flow) -> Finished:
        src, dst = net.hosts[flow.src], net.hosts[flow.dst]
        sender = TCPPacketGenerator(src.env, flow, cc(mss=1000), host=src)
        dst.receivers[flow.fid] = sink = TCPSink(src.env, host=dst)
        sender.out, sink.out = src.tx, dst.tx
        return lambda: sender.last_ack == SIZE

    return start


def roce(control: Callable[[], DCQCN | HPCC] | None) -> Callable[[Network, Flow], Finished]:
    def start(net: Network, flow: Flow) -> Finished:
        src, dst = net.hosts[flow.src], net.hosts[flow.dst]
        sink = RoCESink(src.env, host=dst, size=SIZE)
        cc = control() if control else None
        RoCEPacketGenerator(src.env, flow, host=src, mtu=1000, rto=RTO, sink=sink, cc=cc)
        return lambda: sink.bytes_delivered == SIZE

    return start


def selective(net: Network, flow: Flow) -> Finished:
    src, dst = net.hosts[flow.src], net.hosts[flow.dst]
    sink = SelectiveRoCESink(src.env, host=dst, size=SIZE, mtu=1000, reorder_packets=32)
    SelectiveRoCE(src.env, flow, host=src, sink=sink, rto=RTO, retry_limit=50)
    return lambda: sink.bytes_delivered == SIZE


def swift(net: Network, flow: Flow) -> Finished:
    src, dst = net.hosts[flow.src], net.hosts[flow.dst]
    sink = SwiftSink(src.env, host=dst, size=SIZE, rx_service_rate=RATE)
    cc = Swift(initial_cwnd=16, base_target_ns=8000)
    SwiftRoCE(src.env, flow, host=src, mtu=1000, rto=RTO, cc=cc, sink=sink)
    return lambda: sink.bytes_delivered == SIZE


# These two do not repeat lost packets, so the counts are all there is to check.
def dcqcn(net: Network, flow: Flow) -> Finished:
    src, dst = net.hosts[flow.src], net.hosts[flow.dst]
    DCQCNSource(src.env, flow, DCQCN(RATE), host=src, mtu=1000, sink=DCQCNSink(src.env, host=dst))
    return lambda: True


def constant(net: Network, flow: Flow) -> Finished:
    src, dst = net.hosts[flow.src], net.hosts[flow.dst]
    dst.receivers[flow.fid] = PacketSink(src.env)
    ConstantSource(src, 1000, 1e-6, size=SIZE, flow_id=flow.fid)
    return lambda: True


TRANSPORTS = {
    "Reno": tcp(TCPReno),
    "CUBIC": tcp(TCPCubic),
    "DCTCP": tcp(DCTCP),
    "RoCE": roce(None),
    "RoCE with DCQCN": roce(lambda: DCQCN(RATE)),
    "HPCC": roce(lambda: HPCC(4000, RATE)),
    "selective RoCE": selective,
    "Swift": swift,
    "DCQCN source": dcqcn,
    "constant rate": constant,
}
PLACES = pytest.mark.parametrize(
    "before, after", [(True, False), (False, True), (True, True)], ids=["before", "after", "both"]
)


def drain(env: simpy.Environment, net: Network, outputs: list[Census]) -> None:
    """Run to the end. No packet, place or release may be left anywhere."""
    env.run()
    for output in outputs:
        assert not output.inside
        assert output.buffer.packet_count == output.buffer.byte_size == 0
    for port in net.ports.values():
        if isinstance(port, Scheduler):
            assert not port.upstream_stores and not port.upstream_updates
            assert not any(store.items for store in port.stores.values())


@PLACES
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_every_transport_keeps_its_place_until_the_last_stage(
    transport: str, before: bool, after: bool
) -> None:
    env = simpy.Environment()
    net, outputs = build(env, before, after)

    # Four flows meet on the link between the switches. A fifth goes back.
    finished = []
    for fid, (src, dst) in enumerate(["ac", "bc", "ad", "bd", "ca"]):
        net.route(fid, nx.shortest_path(net.graph, src, dst))
        flow = Flow(fid, src, dst, size=SIZE, start_time=0)
        finished.append(TRANSPORTS[transport](net, flow))

    drain(env, net, outputs)
    assert all(done() for done in finished)
    assert sum(output.dropped for output in outputs) > 0


@PLACES
def test_a_collective_keeps_its_places_until_the_last_stage(before: bool, after: bool) -> None:
    env = simpy.Environment()
    net, outputs = build(env, before, after)
    run = Collective(net, ring_all_reduce(4, SIZE), ["a", "b", "c", "d"])
    drain(env, net, outputs)
    assert run.done.triggered
