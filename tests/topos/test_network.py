"""Packet paths through switches and hosts connected from a graph."""

from itertools import pairwise

import networkx as nx
import pytest
import simpy

from ns.demux.fib_demux import FIBDemux
from ns.flow.cc import TCPReno
from ns.flow.flow import Flow
from ns.flow.hpcc import HPCC
from ns.packet.constant import ConstantSource
from ns.packet.packet import Packet
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.packet.sink import PacketSink
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.port.port import Port
from ns.port.wire import Wire
from ns.scheduler.base import Scheduler
from ns.scheduler.credit import Credit
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer
from ns.scheduler.pfc import PFC
from ns.switch.switch import FairPacketSwitch, SimplePacketSwitch
from ns.topos import dragonfly, fattree, rail
from ns.topos.network import Network
from ns.topos.routing import shortest_path
from ns.utils.recorder import Tap
from ns.utils.schedule import Origin, seconds
from scripts.benchmark import CountingEnvironment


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


@pytest.mark.parametrize("server", ["FIFO", "SP", "DRR", "WRR", "WFQ", "VirtualClock"])
@pytest.mark.parametrize("variable", [[], [("s", "b")], [("a", "s")], [("a", "s"), ("s", "b")]])
def test_only_a_callable_delay_needs_an_extra_event_on_a_dedicated_link(
    server: str,
    variable: list[tuple[str, str]],
) -> None:
    env = CountingEnvironment()
    net = Network(env, line(), rate=8e9, delay=seconds(4), server=server, weights=[1])
    ends = {("a", "s"): net.switches["s"], ("s", "b"): net.hosts["b"]}
    assert type(net.wires) is dict and net.wires.keys() == net.ports.keys()
    for link in variable:
        wire = net.wires[link]
        delay = seconds(wire.fixed_ns)
        wire.delay_dist = lambda d=delay: d
    net.route(0, ["a", "s", "b"])
    net.hosts["b"].receivers[0] = sink = PacketSink(env)
    for i in range(3):
        net.hosts["a"].tx.put(Packet(0, 10, i))
    env.run()
    # At 8 and 4 Gbit/s serialization takes 1 and 2 ns per byte.
    assert sink.arrivals[0] == [seconds(10 + 4 + 20 * i + 7) for i in (1, 2, 3)]
    # Each scheduled output also makes one choice per packet.
    choices = 0 if server == "FIFO" else 3
    assert env.steps == 10 + choices + 3 * len(variable)
    for link, node in ends.items():
        wire = net.wires[link]
        assert net.ports[link].out is wire and wire.out is node
        assert wire.packets_rec == 3 and not wire.store.items


@pytest.mark.parametrize("delay", [0, 0.4e-9])
@pytest.mark.parametrize("server", ["FIFO", "DRR"])
def test_zero_delay_keeps_a_wire_and_its_entry_event(delay: float, server: str) -> None:
    env = CountingEnvironment()
    graph = line()
    graph["s"]["b"]["delay"] = delay
    net = Network(env, graph, rate=8e9, delay=delay, server=server, weights=[1])
    net.route(0, ["a", "s", "b"])
    net.hosts["b"].receivers[0] = sink = PacketSink(env)
    net.hosts["a"].tx.put(Packet(0, 10, 0))
    env.run()
    assert len(net.wires) == 4 and all(not w.fixed_ns for w in net.wires.values())
    assert sink.arrivals[0] == [seconds(30)]
    # One or two choices, two transmissions, two wires and the end of the run.
    assert env.steps == (6 if server == "FIFO" else 7)


def test_a_network_wire_can_be_shared_with_a_callable_delay() -> None:
    env = simpy.Environment()
    net = Network(env, line(), rate=8e9, delay=seconds(4))
    net.hosts["b"].receivers[0] = sink = PacketSink(env)
    port = net.ports["s", "b"]
    assert isinstance(port, Port)
    wire = net.wires["s", "b"]
    delay = seconds(7)
    wire.delay_dist = lambda: delay
    other = Port(env, 8e9, origin=Origin(0))
    other.out = wire

    # The port finishes at 4 and 6 ns. The other sender finishes at 1 and
    # 4 ns, winning the tie because it has the lower origin number.
    port.put(Packet(0, 2, 0))
    port.put(Packet(0, 1, 1))
    other.put(Packet(0, 1, 2))
    other.put(Packet(0, 3, 3))
    env.run()
    assert sink.arrivals[0] == [seconds(t) for t in (8, 11, 11, 13)]
    assert sink.packet_sizes[0] == [1, 3, 2, 1]
    assert wire.packets_rec == 4


def test_loss_installed_by_iterating_over_all_links() -> None:
    env = simpy.Environment()
    net = Network(env, line(), rate=8e9, delay=seconds(4))
    net.route(0, ["a", "s", "b"])
    net.hosts["b"].receivers[0] = sink = PacketSink(env)
    for wire in net.wires.values():
        wire.loss_dist = lambda packet_id: 1
    net.hosts["a"].tx.put(Packet(0, 10, 0))
    env.run()
    assert net.wires["a", "s"].packets_rec == 1
    assert net.wires["s", "b"].packets_rec == 0
    assert not sink.arrivals


@pytest.mark.parametrize("server", ["FIFO", "DRR"])
@pytest.mark.parametrize("via_out", [True, False])
@pytest.mark.parametrize("tap", [True, False])
def test_inserted_stage_or_tap_always_precedes_propagation(
    server: str, via_out: bool, tap: bool
) -> None:
    env = simpy.Environment()
    graph = line()
    rate = 1e9 if tap else 8e8
    graph["s"]["b"].update(rate=rate, delay=1e-6)
    net = Network(env, graph, 8e9, delay=1e-6, buffer_size=2, server=server, weights=[1])
    net.route(0, ["a", "s", "b"])
    net.hosts["b"].receivers[0] = sink = PacketSink(env)
    port = net.ports["s", "b"]
    assert isinstance(port, (Port, Scheduler))
    buffer = net.switches["s"].egress_ports[net.port_numbers["s", "b"]]
    link = port.out if via_out else net.wires["s", "b"]
    departures: list[float] = []

    def observe(packet: Packet) -> None:
        departures.append(env.now)
        link.put(packet)

    if tap:
        port.out = Tap(observe)
    else:
        port.zero_downstream_buffer = True
        port.out = stage = FIFOServer(env, rate, zero_buffer=True)
        stage.out = link

    ConstantSource(net.hosts["a"], 100, 1e-6, size=1200)
    env.run()

    # A 100-byte packet takes 100 ns on the first link. The tap sees the
    # last bit leave the switch 800 ns after it reaches the switch.
    if tap:
        assert buffer.packets_dropped == 0
        assert departures == [seconds(1900 + 1000 * i) for i in range(12)]
        times = [2900 + 1000 * i for i in range(12)]
    else:
        # Each of the two stages takes 1 µs. The buffer holds the packet
        # through both stages, then frees it for the final 1 µs of travel.
        assert buffer.packets_dropped == 4
        times = [4100, 5100, 7100, 8100, 10100, 11100, 13100, 14100]
    assert sink.arrivals[0] == [seconds(t) for t in times]
    assert isinstance(link, Wire) and link.packets_rec == len(times)
    assert buffer.packet_count == 0


def test_a_stage_can_use_the_wire_after_replacing_the_port_output() -> None:
    env = simpy.Environment()
    net = Network(env, line(), rate=8e9)
    net.route(0, ["a", "s", "b"])
    net.hosts["b"].receivers[0] = sink = PacketSink(env)
    port = net.ports["s", "b"]
    assert isinstance(port, Port)
    port.zero_downstream_buffer = True
    port.out = stage = FIFOServer(env, 1e9, zero_buffer=True)
    stage.out = net.wires["s", "b"]
    net.hosts["a"].tx.put(Packet(0, 10, 0))
    env.run()
    assert sink.arrivals[0] == [seconds(10 + 20 + 80 + 7)]


def test_numeric_and_named_nodes_can_share_one_graph() -> None:
    env = simpy.Environment()
    graph = nx.path_graph([0, 1, "router", "server"])
    graph.add_nodes_from([0, "server"], type="host")
    graph.add_nodes_from([1, "router"], type="switch")
    net = Network(env, graph, rate=8e9)
    net.route("video", [0, 1, "router", "server"])
    net.hosts["server"].receivers["video"] = sink = PacketSink(env)
    net.hosts[0].tx.put(Packet(0, 20, 0, flow_id="video"))
    env.run()
    assert sink.arrivals["video"] == [seconds(60)]


def test_fat_tree_numbers_all_ports_including_idle_links() -> None:
    graph = fattree.build(4)
    net = Network(simpy.Environment(), graph, rate=8e9)
    assert [net.hosts[n].origin.number for n in (20, 21, 22, 35)] == [0, 8, 1, 15]
    assert len(net.switches) == 20
    assert len(net.ports) == 96
    assert {p.origin.number for p in net.ports.values()} == set(range(96))
    for edge, port in net.ports.items():
        wire = net.wires[edge]
        assert wire.origin is port.origin
        assert wire.wire_id == wire.origin.number
    # Days' first k=4 benchmark path, from host 0 to host 4.
    path = [20, 6, 5, 2, 13, 14, 28]
    assert [net.ports[e].origin.number for e in pairwise(path)] == [
        0,
        19,
        54,
        90,
        68,
        32,
    ]


def test_dragonfly_host_slots_follow_the_same_order_as_fat_tree() -> None:
    graph = dragonfly.build(2, 1, hosts_per_router=2)
    net = Network(simpy.Environment(), graph, rate=8e9)
    # Six routers. Host labels in ns.py are grouped by router.
    assert [net.hosts[n].origin.number for n in (6, 7, 8, 9)] == [0, 6, 1, 7]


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


@pytest.mark.parametrize(
    "reply, message",
    [
        ([], "host"),
        ([2, 6, 99, 7, 1], "99"),
        ([2, 6, 7, 1], "6.*7"),
        ([6, 8, 7, 1], "host"),
        ([2, 6, 8, 6, 9, 7, 1], "repeat"),
        ([2, 6, 8, 7, 3], "reply.*2.*1"),
        ([0, 6, 8, 7, 1], "reply.*2.*1"),
        ([1, 7, 8, 6, 2], "reply.*2.*1"),
    ],
)
def test_bad_reply_leaves_both_routes_unset(reply: list[int], message: str) -> None:
    graph = rail.build(4, 2, 2, 2)
    net = Network(simpy.Environment(), graph, rate=8e9)
    path, valid = rail.ECMP(graph).routes(1, 2)
    with pytest.raises(ValueError, match=message):
        net.route(5, path, reply_path=reply)

    # A corrected call must not inherit any part of the rejected route.
    for switch in net.switches.values():
        assert 5 not in switch.demux.fib
        assert 5 not in switch.demux.feedback
    net.route(5, path, reply_path=valid)


def test_bad_node_type_and_multihomed_host() -> None:
    graph = line()
    graph.add_node("x")
    with pytest.raises(ValueError, match="x.*type"):
        Network(simpy.Environment(), graph, rate=1e9)
    graph.add_node("x", type="switch")
    graph.add_edge("x", "a")
    with pytest.raises(ValueError, match="a.*one link"):
        Network(simpy.Environment(), graph, rate=1e9)


@pytest.mark.parametrize("option, value", [("delay", -1), ("rate", 0)])
def test_invalid_edge_override_names_the_setting(option: str, value: int) -> None:
    graph = line()
    graph["s"]["b"][option] = value
    with pytest.raises(ValueError, match=option):
        Network(simpy.Environment(), graph, rate=1e9)


def test_rejects_ambiguous_links_and_missing_weights() -> None:
    graph = line()
    env = simpy.Environment()
    for invalid in [nx.MultiGraph(graph), graph.to_directed()]:
        with pytest.raises(ValueError, match="simple undirected"):
            Network(env, invalid, rate=1e9)
    with pytest.raises(ValueError, match="weights"):
        Network(env, graph, rate=1e9, server="DRR")


def test_a_packet_without_a_route_raises_an_error() -> None:
    env = simpy.Environment()
    net = Network(env, line(), rate=8e9)
    net.hosts["a"].tx.put(Packet(0, 10, 0, flow_id=3))
    with pytest.raises(ValueError, match="No route for flow 3"):
        env.run()


def test_tcp_without_its_hosts_says_what_is_missing() -> None:
    env = simpy.Environment()
    net = Network(env, line(), rate=8e9)
    net.route(0, ["a", "s", "b"])
    source = TCPPacketGenerator(env, Flow(0, "a", "b", size=5000), TCPReno())
    source.out = net.hosts["a"].tx
    net.hosts["b"].receivers[0] = sink = TCPSink(env)
    sink.out = net.hosts["b"].tx
    with pytest.raises(ValueError, match="endpoints host="):
        env.run()


@pytest.mark.parametrize("ecn", [None, ECNRamp(1000, 1000, 1, 2000)])
@pytest.mark.parametrize("server", ["FIFO", "DRR"])
@pytest.mark.parametrize("before", [True, False])
def test_added_stage_keeps_the_shared_buffer_limit(
    server: str,
    before: bool,
    ecn: ECNRamp | None,
) -> None:
    env = simpy.Environment()
    net = Network(
        env,
        line(),
        rate=8e9,
        buffer_size=2,
        server=server,
        weights=[1],
        ecn=ecn,
    )
    net.route(0, ["a", "s", "b"])
    net.hosts["b"].receivers[0] = sink = PacketSink(env)
    port = net.ports["s", "b"]
    assert isinstance(port, (Port, Scheduler))
    if before and isinstance(port, Port):
        pytest.skip("A plain FIFO output has no scheduler to put a stage before.")
    buffer = net.switches["s"].egress_ports[net.port_numbers["s", "b"]]
    stage = FIFOServer(env, 1e9, zero_buffer=True)
    if before:
        stage.zero_downstream_buffer = True
        buffer.out, stage.out = stage, port
    else:
        port.zero_downstream_buffer = True
        port.out, stage.out = stage, net.wires["s", "b"]

    for i in range(4):
        net.hosts["a"].tx.put(Packet(0, 10, i))
    env.run(until=seconds(100))
    # The faster stage alone takes 20 ns. Its completion frees no space.
    assert (buffer.packet_count, buffer.packets_dropped) == (2, 2)
    env.run()
    assert sink.arrivals[0] == [seconds(117), seconds(197)]
    assert buffer.packet_count == buffer.byte_size == 0


def test_credits_return_on_both_incoming_links() -> None:
    env = simpy.Environment()
    graph = nx.path_graph(4)
    roles = {0: "host", 1: "switch", 2: "switch", 3: "host"}
    nx.set_node_attributes(graph, roles, "type")
    credit = Credit(1, 100, reverse_delay=seconds(7))
    net = Network(env, graph, rate=8e9, delay=seconds(7), credit=credit)
    net.route(0, [0, 1, 2, 3])
    net.hosts[3].receivers[0] = sink = PacketSink(env)
    for i in range(3):
        net.hosts[0].tx.put(Packet(0, 100, i))
    env.run()
    # Three hops of 107 ns. Each packet waits for a 64-byte credit return.
    assert sink.arrivals[0] == [seconds(t) for t in (321, 499, 677)]
    assert net.hosts[0].available_credits == 1


@pytest.mark.parametrize("pause, count", [(False, 4), (True, 6)])
def test_pfc_pauses_the_sending_host(pause: bool, count: int) -> None:
    env = simpy.Environment()
    graph = line()
    graph["s"]["b"]["rate"] = 2e9
    pfc = PFC(xoff=100, xon=0, buffer_capacity=200, host_links=pause)
    net = Network(env, graph, rate=8e9, pfc=pfc, waiting_limit=2)
    net.route(0, ["a", "s", "b"])
    net.hosts["b"].receivers[0] = sink = PacketSink(env)
    for i in range(6):
        net.hosts["a"].tx.put(Packet(0, 100, i))
    env.run()
    assert sink.packets_received[0] == count
    assert net.switches["s"].egress_ports[1].packets_dropped == 6 - count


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
    control.kind = "dcqcn_cnp"
    assert control.is_roce_control and control.ack is None
    net.hosts["b"].tx.put(control)
    env.run()
    assert feedback.bytes_received == {0: 64}
    assert not data.bytes_received


@pytest.mark.parametrize("kind", ["tcp_ack", "roce_nack", "dcqcn_cnp"])
def test_replies_use_their_own_spine(kind: str) -> None:
    env = simpy.Environment()
    graph = rail.build(4, 2, 2, 2)
    for _, _, edge in graph.edges(data=True):
        if edge["type"] == "rail_spine":
            edge.update(rate=16e9, delay=seconds(13))
    net = Network(env, graph, rate=8e9, delay=seconds(7))
    net.route(0, *rail.ECMP(graph).routes(1, 2))
    net.hosts[1].senders[0] = sink = PacketSink(env)

    # An ACK or NACK can echo congestion at byte zero. A CNP has no ACK field.
    packet = Packet(0, 64, 0)
    packet.kind = kind
    if kind != "dcqcn_cnp":
        packet.ack = 0
        packet.ece = True
    net.hosts[2].tx.put(packet)
    env.run()

    # Two NIC links at 1 ns per byte, two uplinks at half that.
    assert sink.arrivals[0] == [seconds(2 * (64 + 7) + 2 * (32 + 13))]
    assert net.switches[8].demux.packets_received == 1
    assert net.switches[9].demux.packets_received == 0
    assert 0 not in net.switches[8].demux.fib
    assert 0 not in net.switches[9].demux.feedback


def test_hpcc_counts_data_switches_when_the_reply_path_is_longer() -> None:
    env = simpy.Environment()
    graph = nx.path_graph(5)
    graph.add_edge(1, 3)
    graph.add_nodes_from([0, 4], type="host")
    graph.add_nodes_from([1, 2, 3], type="switch")
    net = Network(env, graph, rate=8e9, telemetry=True)
    net.route(0, [0, 1, 3, 4], [4, 3, 2, 1, 0])

    # At 1 ns per byte the two 8-byte data stamps cost 16 ns on each link,
    # including all four links of the ACK.
    rtt_ns = 3 * (1000 + 16) + 4 * (64 + 16)
    cc = HPCC(base_rtt_ns=rtt_ns, max_rate=8e9, int_bytes_per_hop=8)
    sink = RoCESink(env, host=net.hosts[4], size=1000)
    sender = RoCEPacketGenerator(
        env, Flow(0, 0, 4, size=1000), host=net.hosts[0], mtu=1000, rto=0, cc=cc, sink=sink
    )
    env.run(until=sender.action)
    assert sink.bytes_received[0] == 1016
    assert env.now == seconds(rtt_ns)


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
