"""DRILL(2, 1): worked cases, computed by hand from the paper (SIGCOMM 2017, sections 3.2 and 3.4).

The hashes come from a separate SplitMix64 program. Two fabrics:

* `RAIL`: 2 leaves (switches 0 and 1) and 4 spines (switches 2, 3, 4 and 5).
* `TREE`: a fat tree with k = 4. Leaves are 0-7 (two per pod), aggregation switches 8-15 (two per
  pod), and cores 16-19.
"""

from collections.abc import Hashable
from itertools import pairwise

import networkx as nx
import pytest
import simpy

from ns.demux.adaptive import AdaptivePorts, Drill, choose, samples
from ns.flow.flow import Flow
from ns.flow.hpcc import HPCC
from ns.flow.swift import Swift
from ns.packet.packet import Packet
from ns.packet.roce_generator import RoCEPacketGenerator, SelectiveRoCE
from ns.packet.roce_sink import RoCESink, SelectiveRoCESink, SwiftSink
from ns.packet.sink import PacketSink
from ns.packet.swift import SwiftRoCE
from ns.scheduler.base import Scheduler
from ns.scheduler.ecn import ECNRamp
from ns.topos import dragonfly, fattree, rail
from ns.topos.network import Network
from ns.topos.routing import all_shortest_paths
from ns.utils.recorder import Tap
from ns.utils.schedule import ARRIVAL, SERVICE, call_at, seconds
from ns.utils.splitmix import mix

RAIL = rail.build(10, 2, 5, 4)
TREE = fattree.build(4)


def load(a: int, b: int, c: int, d: int):
    """Bytes at the ports to switches 2, 3, 4 and 5."""
    return {2: a, 3: b, 4: c, 5: d}.__getitem__


# 1 to 5. The choice


@pytest.mark.parametrize(
    ("bytes_", "memory", "port"),
    [
        # 1. The first sample has the fewest bytes.
        ((100, 200, 300, 400), 4, 2),
        # 2. The second sample.
        ((200, 100, 300, 400), 4, 3),
        # 3. The remembered port. Port 5 has fewer still, but is neither sampled nor remembered.
        ((300, 200, 100, 0), 4, 4),
        # 3b. The remembered port was the least loaded before, and now has the most bytes.
        ((300, 200, 900, 0), 4, 3),
        # 4. Ties: the first sample, then the second, then the memory.
        ((0, 0, 0, 0), 4, 2),
        ((200, 100, 100, 0), 4, 3),
        ((100, 200, 100, 0), 4, 2),
        # 4b. One byte decides.
        ((100, 99, 98, 0), 4, 4),
        # 5. The first decision of a switch has no memory.
        ((200, 100, 0, 0), None, 3),
    ],
)
def test_the_choice(bytes_: tuple[int, int, int, int], memory: int | None, port: int) -> None:
    assert choose(load(*bytes_), 2, 3, memory) == port


# 6. The samples, with seed 7


def test_the_hashes() -> None:
    assert mix(7 ^ 0x4452494C4C5F5331, 0, 0) == 0x9A745E6F60165E86
    assert mix(7 ^ 0x4452494C4C5F5332, 0, 0) == 0x25DE77326AD8FC80


@pytest.mark.parametrize(
    ("switch", "count", "pairs"),
    [
        # In decision 0 the second draw is 2 of the three remaining positions 0, 1 and 3.
        (
            0,
            4,
            [(2, 3), (0, 1), (0, 3), (3, 2), (3, 1), (0, 1), (0, 2), (1, 3), (3, 0), (0, 2)],
        ),
        (8, 4, [(1, 0), (2, 3), (0, 3), (3, 0), (3, 0), (0, 3)]),
        # Two candidates are always both samples, in either order.
        (0, 2, [(0, 1), (0, 1), (0, 1), (1, 0), (1, 0), (0, 1)]),
        (0, 3, [(2, 0), (0, 2), (2, 0), (2, 0), (1, 0), (0, 2)]),
    ],
)
def test_the_samples(switch: int, count: int, pairs: list[tuple[int, int]]) -> None:
    assert [samples(7, switch, n, count) for n in range(len(pairs))] == pairs


# 7. The candidates


def host_at(net: Network, leaf: int) -> int:
    """The first host of a leaf, by the number of the leaf."""
    name = list(net.switches)[leaf]
    return min(v for v in net.graph[name] if v in net.hosts)


def routed(graph: nx.Graph, src_leaf: int, dst_leaf: int, **options) -> Network:
    net = Network(simpy.Environment(), graph, 8e9, adaptive=True, **options)
    src, dst = host_at(net, src_leaf), host_at(net, dst_leaf)
    net.route_adaptive(0, all_shortest_paths(graph, src, dst), seed=7)
    return net


def next_switches(net: Network, switch: int) -> list[int]:
    """The numbers of the switches behind the candidate outputs of flow 0."""
    names = list(net.switches)
    ports = net.switches[names[switch]].demux.fib[0]
    assert isinstance(ports, AdaptivePorts)
    behind = {i: v for (u, v), i in net.port_numbers.items() if u == names[switch]}
    return [names.index(behind[p]) for p in ports.outputs]


def test_the_candidates_of_a_rail_fabric() -> None:
    net = routed(RAIL, 0, 1)
    assert next_switches(net, 0) == [2, 3, 4, 5]
    assert next_switches(net, 3) == [1]


@pytest.mark.parametrize(
    ("dst_leaf", "switch", "behind"),
    [
        # From leaf 0 to leaf 6 in pod 3: up to 8 or 9, up to a core, then one way down.
        (6, 0, [8, 9]),
        (6, 8, [16, 17]),
        (6, 9, [18, 19]),
        (6, 17, [14]),
        (6, 14, [6]),
        # To leaf 1 of the same pod: one way down from 8.
        (1, 8, [1]),
    ],
)
def test_the_candidates_of_a_fat_tree(dst_leaf: int, switch: int, behind: list[int]) -> None:
    assert next_switches(routed(TREE, 0, dst_leaf), switch) == behind


@pytest.mark.parametrize("dst_leaf", [1, 6])
def test_the_walks_are_the_shortest_paths(dst_leaf: int) -> None:
    net = routed(TREE, 0, dst_leaf)

    def walks(switch: int) -> list[list[int]]:
        if switch == dst_leaf:
            return [[switch]]
        return [[switch, *w] for n in next_switches(net, switch) for w in walks(n)]

    names = list(net.switches)
    paths = all_shortest_paths(TREE, host_at(net, 0), host_at(net, dst_leaf))
    assert walks(0) == [[names.index(v) for v in path[1:-1]] for path in paths]


# Runs of one switch: leaf 0 of the rail fabric, whose outputs lead to switches 2, 3, 4 and 5.
# Data arrives from host 0 for the host at leaf 1. The samples are those of case 6.


class Leaf:
    """Leaf 0 alone. Packets go straight into the switch, and links of 1 byte per ns follow it."""

    def __init__(self, **options) -> None:
        self.net = Network(simpy.Environment(), RAIL, 8e9, adaptive=True, **options)
        self.net.route_adaptive(0, all_shortest_paths(RAIL, 0, 9), seed=7)
        self.net.route_adaptive(1, all_shortest_paths(RAIL, 9, 0), seed=7)
        self.env = next(iter(self.net.hosts.values())).env
        self.name = next(iter(self.net.switches))
        self.switch = self.net.switches[self.name]
        self.drill = self.net.drills[self.name]
        self.ports = [self.net.port_numbers[self.name, v] for v in list(self.net.switches)[2:]]
        self.sent: list[tuple[int, int]] = []
        self.count = 0

        # Note which output takes each packet, by the number of the switch behind it.
        demux = self.switch.demux
        self.outs = list(demux.outs)
        demux.outs = [Tap(self.record(i, out)) for i, out in enumerate(self.outs)]

    def record(self, port: int, out):
        def put(packet: Packet):
            result = out.put(packet)
            if port in self.ports and result is not None:
                self.sent.append((packet.packet_id, self.ports.index(port) + 2))
            return result

        return put

    def data(self, size: int):
        self.count += 1
        packet = Packet(0, size, self.count, flow_id=0)
        return self.switch.put(packet)

    def bytes(self) -> list[float]:
        return [self.drill.load(port) for port in self.ports]

    def memory(self) -> int | None:
        return None if self.drill.memory is None else self.ports.index(self.drill.memory) + 2

    def preload(self, *sizes: int) -> None:
        """Put bytes at the ports to switches 2, 3, 4 and 5 without a decision."""
        for port, size in zip(self.ports, sizes, strict=True):
            if size:
                self.outs[port].put(Packet(0, size, 0, flow_id=0))


# A plain port, and a scheduler with a buffer in front of it. On links with a delay both note the end
# of a transmission in advance, and no event tells the switch that a packet has left.
STEP = ECNRamp(10**9, 10**9, 1, 10**9)
KINDS = [
    {"delay": delay, **server}
    for delay in (0, 1e-6)
    for server in ({}, {"ecn": STEP}, {"server": "DRR", "weights": {0: 1500}})
]


@pytest.mark.parametrize("options", KINDS)
def test_six_arrivals_at_one_instant_see_each_other(options) -> None:
    """8. Each packet sees the ones before it, although none has left yet."""
    leaf = Leaf(**options)
    for size in (1000, 1000, 1000, 500, 1000, 1000):
        leaf.data(size)
    assert leaf.sent == [(1, 4), (2, 2), (3, 5), (4, 5), (5, 3), (6, 2)]
    assert leaf.bytes() == [2000, 1000, 1000, 1500]
    assert (leaf.memory(), leaf.drill.decisions) == (2, 6)


@pytest.mark.parametrize("options", KINDS)
def test_the_packet_in_service_counts(options) -> None:
    """9 and 9b. Its whole size stays until its last bit has left."""
    leaf = Leaf(**options)
    for size in (1000, 1000, 1000, 500, 1000, 1000):
        leaf.data(size)
    leaf.env.run(until=seconds(999))
    assert leaf.bytes() == [2000, 1000, 1000, 1500]

    leaf.data(1000)
    leaf.data(200)
    assert leaf.sent[6:] == [(7, 4), (8, 3)]
    assert leaf.bytes() == [2000, 1200, 2000, 1500]
    assert (leaf.memory(), leaf.drill.decisions) == (3, 8)

    # At 1,000 ns each port has sent its first packet.
    leaf.env.run(until=seconds(1001))
    assert leaf.bytes() == [1000, 200, 1000, 500]


@pytest.mark.parametrize("options", KINDS)
def test_a_busy_port_with_an_empty_queue(options) -> None:
    """9c. Port 2 only transmits, and port 5 is idle: 1,000 bytes against 0."""
    leaf = Leaf(**options)
    for now in (0, 10, 20):
        call_at(leaf.env, now, leaf.data, 1000)
    leaf.env.run(until=seconds(21))
    assert leaf.sent == [(1, 4), (2, 2), (3, 5)]
    assert leaf.bytes() == [1000, 0, 1000, 1000]


@pytest.mark.parametrize("options", KINDS)
@pytest.mark.parametrize("phase", [ARRIVAL, SERVICE + 1])
def test_an_arrival_at_the_end_of_a_transmission_still_sees_it(options, phase: int) -> None:
    """The arrival comes first by the event key, whichever event ran first here."""
    leaf = Leaf(**options)
    seen = []

    def look(_) -> None:
        seen.append(leaf.bytes())

    leaf.data(1000)
    call_at(leaf.env, 1000, look, None, priority=phase, key=10**9)
    call_at(leaf.env, 1001, look, None)
    leaf.env.run(until=seconds(1002))
    assert seen == [[0, 0, 1000, 0], [0, 0, 0, 0]]


@pytest.mark.parametrize(
    ("sizes", "bytes_"), [((1000, 500), [500, 0, 1000, 0]), ((500, 1000), [1000, 0, 500, 0])]
)
def test_the_order_of_two_arrivals_decides(sizes, bytes_) -> None:
    """10."""
    leaf = Leaf()
    for size in sizes:
        leaf.data(size)
    assert leaf.bytes() == bytes_


@pytest.mark.parametrize("options", [{"waiting_limit": 1}, {"buffer_size": 1}])
def test_a_dropped_packet_counts_as_a_decision(options) -> None:
    """11. Port 5 is full. The packet is dropped, although port 3 is empty."""
    leaf = Leaf(**options)
    results = [leaf.data(size) for size in (1000, 1000, 1000, 500)]
    assert [result is not None for result in results] == [True, True, True, False]
    assert leaf.bytes() == [1000, 0, 1000, 1000]
    assert (leaf.memory(), leaf.drill.decisions) == (5, 4)


def test_the_memory_wins() -> None:
    """12. Decision 5 samples ports 2 and 3 with 300 bytes, and remembers port 4 with 100."""
    leaf = Leaf()
    leaf.preload(300, 300, 100, 0)
    leaf.drill.memory, leaf.drill.decisions = leaf.ports[2], 5
    leaf.data(1000)
    assert leaf.bytes() == [300, 300, 1100, 0]
    assert (leaf.memory(), leaf.drill.decisions) == (4, 6)


# 13 and 14. Data and replies choose wherever there are two or more next hops.


def test_one_candidate_draws_nothing() -> None:
    """13. Spine 3 to leaf 1, and leaf 1 to host 9."""
    net = Leaf().net
    names = list(net.switches)
    for number in (3, 1):
        assert net.switches[names[number]].put(Packet(0, 1000, 1, flow_id=0)) is not None
    assert names[3] not in net.drills
    # Leaf 1 has a choice for the other direction only.
    drill = net.drills[names[1]]
    assert (drill.memory, drill.decisions) == (None, 0)


@pytest.mark.parametrize(
    "kind", ["tcp_ack", "roce_selective_ack", "roce_selective_nack", "dcqcn_cnp"]
)
def test_a_reply_can_take_the_remembered_port(kind: str) -> None:
    """14. Decision 5 samples 2 and 3. The remembered port 4 has fewer bytes."""
    leaf = Leaf()
    leaf.preload(300, 300, 100, 0)
    leaf.drill.memory, leaf.drill.decisions = leaf.ports[2], 5
    reply = Packet(0, 64, 9, flow_id=1)
    reply.kind = kind
    if kind == "tcp_ack":
        reply.ack = 0
    leaf.switch.put(reply)
    assert leaf.sent == [(9, 4)]
    assert leaf.bytes() == [300, 300, 164, 0]
    assert (leaf.memory(), leaf.drill.decisions) == (4, 6)


def test_data_and_replies_share_the_draws_queues_and_memory() -> None:
    """14b. Two ACKs to host 9 arrive between three data packets."""
    leaf = Leaf()
    for number in range(1, 6):
        if number % 2:
            packet = Packet(0, 1000, number, flow_id=0)
        else:
            packet = Packet(0, 64, number, flow_id=1)
            packet.ack = 0
        leaf.switch.put(packet)
    assert leaf.sent == [(1, 4), (2, 2), (3, 5), (4, 5), (5, 3)]
    assert leaf.bytes() == [64, 1000, 1000, 1064]
    assert (leaf.memory(), leaf.drill.decisions) == (3, 5)


def test_two_acks_choose_at_both_levels_of_a_fat_tree() -> None:
    """14c. The second ACK sees the first one's 64 bytes on the way to switch 15."""
    net = routed(TREE, 0, 6)
    names = list(net.switches)
    source = net.hosts[host_at(net, 0)]
    replies: list[Packet] = []
    source.senders[0] = Tap(replies.append)
    for i in (1, 2):
        reply = Packet(0, 64, i, flow_id=0)
        reply.ack = 0
        net.switches[names[6]].put(reply)
    source.env.run()
    # Both paths have the same delay. The ACKs can reach the last switch in either order.
    assert sorted(p.packet_id for p in replies) == [1, 2]
    routes = {1: [6, 15, 18, 9, 0], 2: [6, 14, 17, 8, 0]}
    for reply in replies:
        route = routes[reply.packet_id]
        path = [names[s] for s in route] + [host_at(net, 0)]
        assert list(reply.perhop_time) == [
            f"{u}_{net.port_numbers[u, v]}" for u, v in pairwise(path)
        ]


# 15. What is refused


def test_the_network_must_be_adaptive_from_the_start() -> None:
    net = Network(simpy.Environment(), RAIL, 8e9)
    src, dst = host_at(net, 0), host_at(net, 1)
    with pytest.raises(ValueError, match="adaptive=True"):
        net.route_adaptive(0, all_shortest_paths(RAIL, src, dst), seed=7)


def test_equal_rates_within_a_stage_are_enough() -> None:
    graph = TREE.copy()
    for u, v in graph.edges:
        if "core" in (graph.nodes[u]["layer"], graph.nodes[v]["layer"]):
            graph[u][v]["rate"] = 32e9
    routed(graph, 0, 6)


def test_unequal_rates_within_a_stage_are_refused() -> None:
    """One slow cable from aggregation switch 8 to core 17, which this flow does not even use."""
    graph = TREE.copy()
    names = list(Network(simpy.Environment(), graph, 8e9).switches)
    graph[names[8]][names[17]]["rate"] = 4e9
    with pytest.raises(ValueError, match="same rate"):
        routed(graph, 2, 6)


def test_other_topologies_are_refused() -> None:
    graph = dragonfly.build(2, 1, 1)
    with pytest.raises(ValueError, match="fat tree or a rail fabric"):
        routed(graph, 0, 1)


def test_every_flow_must_have_all_shortest_paths() -> None:
    net = routed(RAIL, 0, 1)
    paths = all_shortest_paths(RAIL, host_at(net, 0), host_at(net, 1))
    with pytest.raises(ValueError, match="all shortest paths"):
        net.route_adaptive(1, paths[:2], seed=7)
    with pytest.raises(ValueError, match="same seed"):
        net.route_adaptive(1, paths, seed=8)


def start(net: Network, kind: str, src: Hashable, dst: Hashable) -> None:
    """Create the sender of flow 0."""
    a, b = net.hosts[src], net.hosts[dst]
    flow = Flow(0, src, dst, size=5000)
    if kind == "selective":
        sink = SelectiveRoCESink(b.env, host=b, size=5000, mtu=1000)
        SelectiveRoCE(a.env, flow, host=a, sink=sink, rto=1e-3)
    elif kind == "swift":
        cc = Swift(mtu=1000, total_bytes=5000, hops=4)
        SwiftRoCE(
            a.env,
            flow,
            host=a,
            mtu=1000,
            rto=1e-3,
            cc=cc,
            sink=SwiftSink(b.env, host=b, size=5000),
        )
    else:
        cc = HPCC(10_000, 8e9) if kind == "hpcc" else None
        sink = RoCESink(b.env, host=b, size=5000)
        RoCEPacketGenerator(a.env, flow, host=a, sink=sink, mtu=1000, rto=1e-3, cc=cc)


@pytest.mark.parametrize("kind", ["go_back_n", "swift", "hpcc"])
def test_go_back_n_is_refused(kind: str) -> None:
    net = routed(RAIL, 0, 1, telemetry=True)
    with pytest.raises(ValueError, match="Go-back-N"):
        start(net, kind, host_at(net, 0), host_at(net, 1))


def test_go_back_n_is_refused_if_the_sender_is_there_first() -> None:
    net = Network(simpy.Environment(), RAIL, 8e9, adaptive=True)
    src, dst = host_at(net, 0), host_at(net, 1)
    start(net, "go_back_n", src, dst)
    with pytest.raises(ValueError, match="Go-back-N"):
        net.route_adaptive(0, all_shortest_paths(RAIL, src, dst), seed=7)


def test_go_back_n_is_allowed_where_there_is_only_one_path() -> None:
    net = Network(simpy.Environment(), rail.build(8, 2, 2, 4), 8e9, adaptive=True)
    leaf = next(iter(net.switches))
    src, dst = [v for v in net.graph[leaf] if v in net.hosts][:2]
    net.route_adaptive(0, all_shortest_paths(net.graph, src, dst), seed=7)
    start(net, "go_back_n", src, dst)


# One switch counts as one sender


def test_the_outputs_of_a_switch_share_its_number_and_its_sequence() -> None:
    net = Network(simpy.Environment(), RAIL, 8e9, adaptive=True)
    hosts = len(net.hosts)
    for i, (u, switch) in enumerate(net.switches.items()):
        origins = [port.origin for port in switch.ports]
        assert {origin.number for origin in origins} == {hosts + i}
        assert [origin.slot for origin in origins] == list(range(len(origins)))
        assert all(net.ports[u, v].origin is net.wires[u, v].origin for v in RAIL[u])

        # One count for all of them, so the events go in the order in which they were made.
        keys = [origin.draw() for origin in [*origins, *reversed(origins)]]
        assert keys == list(range(keys[0], keys[0] + len(keys)))

    # Links keep numbers of their own, and a host takes every (hosts + switches)-th packet ID.
    assert [wire.wire_id for wire in net.wires.values()] == list(range(2 * RAIL.number_of_edges()))
    host = list(net.hosts.values())[3]
    assert [host.next_packet_id() for _ in range(2)] == [3, 3 + hosts + len(net.switches)]


def test_a_mark_is_drawn_by_the_switch_and_its_port() -> None:
    """With a ramp from 1 to 2,000 bytes, a packet of 1,000 bytes is marked in half of the draws."""
    marks = {}
    for adaptive in (False, True):
        ramp = ECNRamp(1, 2001, 1, 10**9, seed=5)
        net = Network(simpy.Environment(), RAIL, 8e9, ecn=ramp, adaptive=adaptive)
        ports = list(net.switches.values())[1].ports
        for port in ports:
            for uid in range(50):
                packet = Packet(0, 1000, uid, flow_id=0)
                packet.uid = uid
                assert isinstance(port, Scheduler)
                port._mark(packet, 1001)
                marks[adaptive, port.origin.number, port.origin.slot, uid] = packet.ce

    # The draws are those of the formula, with the number of the sender and its slot.
    for (_, number, slot, uid), marked in marks.items():
        draw = mix(5 ^ int.from_bytes(b"ECN_RAMP"), number, slot, uid)
        assert marked == (draw < 1 << 63)
    numbers = {(adaptive, number) for adaptive, number, _, _ in marks}
    assert len([n for adaptive, n in numbers if adaptive]) == 1
    assert len([n for adaptive, n in numbers if not adaptive]) == len(ports)


# Whole runs


@pytest.mark.parametrize("per_receiver", [1, 2])
def test_a_flow_with_selective_recovery_repairs_its_losses(per_receiver: int) -> None:
    """Every packet goes to the least loaded of two samples and the memory, on every switch."""
    graph = fattree.build(4)
    env = simpy.Environment()
    net = Network(env, graph, 8e9, delay=1e-6, waiting_limit=2, adaptive=True)
    hosts = sorted(v for v in graph if v in net.hosts)

    # Check each decision against the loads just before it.
    checked = []
    original = Drill.select

    def select(self: Drill) -> int:
        i, j = samples(self.seed, self.switch, self.decisions, len(self.outputs))
        among = {self.outputs[i], self.outputs[j]} | (
            {self.memory} if self.memory is not None else set()
        )
        loads = {port: self.load(port) for port in among}
        out = original(self)
        assert loads[out] == min(loads.values())
        checked.append((self.switch, out))
        return out

    sinks = []
    senders = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Drill, "select", select)
        for fid in range(8):
            # Two flows per receiver fill its last link even when the uplinks balance perfectly.
            src, dst = hosts[fid], hosts[15 - fid // per_receiver]
            net.route_adaptive(fid, all_shortest_paths(graph, src, dst), seed=3)
            sink = SelectiveRoCESink(env, host=net.hosts[dst], size=100_000, mtu=1000)
            flow = Flow(fid, src, dst, size=100_000)
            sender = SelectiveRoCE(
                env, flow, host=net.hosts[src], sink=sink, rto=1e-4, retry_limit=50
            )
            senders.append(sender)
            sinks.append(sink)
        env.run()

    assert all(sum(sink.bytes_received.values()) >= 100_000 for sink in sinks)
    assert all(sender.action.value for sender in senders)
    drops = sum(p.packets_dropped for s in net.switches.values() for p in s.egress_ports)
    repeats = sum(sender.retransmissions for sender in senders)
    if per_receiver == 1:
        assert drops == repeats == 0
        # Each of 800 data packets and its ACK chooses at two switches.
        assert len(checked) == 800 * 2 * 2
    else:
        assert drops > 0 and repeats > 0
    assert len(checked) == sum(drill.decisions for drill in net.drills.values())
    # Leaves and aggregation switches decide, and use both of their uplinks. Cores do not.
    assert {switch for switch, _ in checked} <= set(range(16))
    assert all(len({o for s, o in checked if s == switch}) == 2 for switch, _ in checked)


def test_a_decision_avoids_a_busy_spine() -> None:
    """With two spines both are samples, so no packet joins the longer queue."""
    graph = rail.build(4, 2, 2, 2)
    env = simpy.Environment()
    net = Network(env, graph, 8e9, adaptive=True)
    src, dst = host_at(net, 0), host_at(net, 1)
    net.route_adaptive(0, all_shortest_paths(graph, src, dst))
    sink = net.hosts[dst].receivers[0] = PacketSink(env)
    leaf, _, spine, _ = net.switches
    busy = net.ports[leaf, spine]
    # 20,000 bytes of another flow wait for the first spine until 20 us.
    net.route(1, all_shortest_paths(graph, src, dst)[0])
    net.hosts[dst].receivers[1] = PacketSink(env)
    for i in range(20):
        busy.put(Packet(0, 1000, i, flow_id=1))
    for i in range(10):
        net.hosts[src].tx.put(Packet(0, 1000, i, flow_id=0))
    env.run()
    assert sink.packets_received[0] == 10
    # None of the ten packets went to the busy spine.
    assert net.switches[spine].demux.packets_received == 20


def test_other_flows_keep_their_routes() -> None:
    """Other flows keep their fixed routes beside an adaptive one."""
    net = routed(RAIL, 0, 1)
    src, dst = host_at(net, 0), host_at(net, 1)
    path = all_shortest_paths(RAIL, src, dst)[2]
    net.route(1, path)
    for u, v in pairwise(path[1:]):
        assert net.switches[u].demux.fib[1] == net.port_numbers[u, v]
