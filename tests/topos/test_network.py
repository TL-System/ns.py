"""Packet paths through switches and hosts connected from a graph."""

from itertools import pairwise

import networkx as nx
import pytest
import simpy

from ns.demux.fib_demux import FIBDemux
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.packet.tcp_sink import TCPSink
from ns.scheduler.ecn import ECNRamp
from ns.switch.switch import FairPacketSwitch, SimplePacketSwitch
from ns.topos import fattree
from ns.topos.network import Network
from ns.topos.routing import shortest_path
from ns.utils.schedule import Origin, seconds


def line() -> nx.Graph:
    graph = nx.Graph()
    graph.add_nodes_from(["b", "a"], type="host")
    graph.add_node("s", type="switch")
    graph.add_edge("b", "s", rate=4e9, delay=seconds(7))
    graph.add_edge("s", "a")
    return graph


def test_link_settings_apply_in_both_directions() -> None:
    env = simpy.Environment()
    net = Network(env, line(), rate=8e9, delay=seconds(4))
    net.route(17, ["a", "s", "b"])
    source, destination = net.hosts["a"], net.hosts["b"]
    source.senders[17] = replies = PacketSink(env)
    destination.receivers[17] = data = TCPSink(env, host=destination)
    source.tx.put(Packet(0, 10, 0, flow_id=17))
    env.run()
    # At 8 and 4 Gbit/s serialization takes 1 and 2 ns per byte.
    assert data.arrivals[17] == [seconds(10 + 4 + 20 + 7)]
    assert replies.arrivals[17] == [seconds(41 + 80 + 7 + 40 + 4)]
    assert net.switches["s"].demux.packets_received == 2
    assert all(wire.packets_rec == 1 for wire in net.wires.values())


def test_fat_tree_numbers_all_ports_including_idle_links() -> None:
    graph = fattree.build(4)
    net = Network(simpy.Environment(), graph, rate=8e9)
    assert [net.hosts[n].origin.number for n in (20, 21, 22, 35)] == [0, 8, 1, 15]
    assert len(net.switches) == 20
    assert len(net.ports) == len(net.wires) == 96
    assert {p.origin.number for p in net.ports.values()} == set(range(96))
    for edge, wire in net.wires.items():
        assert wire.origin is net.ports[edge].origin
        assert wire.wire_id == wire.origin.number
    # Days' first k=4 benchmark path, from host 0 to host 4.
    path = [20, 6, 5, 2, 13, 14, 28]
    assert [net.ports[e].origin.number for e in pairwise(path)] == [
        0, 19, 54, 90, 68, 32,
    ]


@pytest.mark.parametrize(
    "path, message",
    [
        ([], "host"),
        ([20, 6, 100], "100"),
        ([20, 6, 7, 22], "6.*7"),
        ([6, 20], "host"),
        ([20, 6, 4, 6, 21], "repeat"),
    ],
)
def test_invalid_path_does_not_reserve_the_flow(path: list[int], message: str) -> None:
    graph = fattree.build(4)
    net = Network(simpy.Environment(), graph, rate=8e9)
    with pytest.raises(ValueError, match=message):
        net.route(1, path)
    net.route(1, shortest_path(graph, 20, 22))
    with pytest.raises(ValueError, match="already"):
        net.route(1, shortest_path(graph, 23, 24))


def test_bad_node_type_and_multihomed_host() -> None:
    graph = line()
    graph.add_node("x")
    with pytest.raises(ValueError, match="x.*type"):
        Network(simpy.Environment(), graph, rate=1e9)
    graph.add_node("x", type="switch")
    graph.add_edge("x", "a")
    with pytest.raises(ValueError, match="a.*one link"):
        Network(simpy.Environment(), graph, rate=1e9)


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


def test_control_packet_without_an_ack_takes_the_reverse_route() -> None:
    env = simpy.Environment()
    net = Network(env, line(), rate=8e9)
    net.route(0, ["a", "s", "b"])
    net.hosts["a"].senders[0] = feedback = PacketSink(env)
    net.hosts["b"].receivers[0] = data = PacketSink(env)
    control = Packet(0, 64, 0)
    control.kind = "roce_nack"
    assert control.is_roce_control and control.ack is None
    net.hosts["b"].tx.put(control)
    env.run()
    assert feedback.bytes_received == {0: 64}
    assert not data.bytes_received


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
