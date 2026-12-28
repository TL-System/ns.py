"""Each switch hashes the flow label: the paths of data and replies on both kinds of fabric."""

from collections.abc import Hashable

import networkx as nx
import pytest
import simpy

from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.topos import fattree, leaf_spine, rail
from ns.topos.network import Network
from ns.topos.routing import all_shortest_paths, entropy_paths, spray_flow_key

LABELS = [643263, 884988, 783371, 356510]


def first_host(graph: nx.Graph, switch: Hashable) -> int:
    return min(v for v in graph[switch] if graph.nodes[v]["type"] == "host")


def ends(graph: nx.Graph) -> tuple[int, int]:
    """Two hosts on different leaves."""
    hosts = sorted(v for v in graph if graph.nodes[v]["type"] == "host")
    return hosts[0], hosts[-1]


def ranks(graph: nx.Graph) -> tuple[list[int], list[int]]:
    """Send one packet with each label in both directions and note the paths by their rank.

    The keys are those of host 0 and host 5 with scenario seed 42 and flow seed 7. The packets
    go from the first host of switch 0 to the first host of switch 5.
    """
    env = simpy.Environment()
    net = Network(env, graph, 8e9)
    names = list(net.switches)
    a, b = (first_host(graph, names[i]) for i in (0, 5))
    paths = all_shortest_paths(graph, a, b)
    data = spray_flow_key(42, 7, 0, 5)
    reply = spray_flow_key(42, 7, 5, 0, direction=1)
    net.route_by_label(0, paths, seed=42, keys=(data, reply))

    out: list[list[int]] = []
    for src, dst, is_reply in ((a, b, False), (b, a, True)):
        wanted = all_shortest_paths(graph, src, dst)
        found = []
        for label in LABELS:
            packet = Packet(0, 100, 0, flow_id=0)
            packet.flow_label = label
            packet.ack = 0 if is_reply else None
            sink = PacketSink(env)
            net.hosts[dst].receivers[0] = sink
            net.hosts[src].tx.put(packet)
            env.run()

            # A switch notes the arrival under "{switch}_{port}".
            visited = [int(str(hop).split("_")[0]) for hop in packet.perhop_time]
            found.append(wanted.index([src, *visited, dst]))
        out.append(found)
    return out[0], out[1]


def test_data_and_replies_on_the_fat_tree() -> None:
    # The second move draws another label with the same path.
    assert ranks(fattree.build(4)) == ([0, 2, 2, 3], [1, 3, 0, 1])


def test_data_and_replies_on_the_rail_fabric() -> None:
    # 8 access switches in two segments and 4 spines.
    assert ranks(rail.build(16, 4, 2, 4)) == ([2, 3, 1, 3], [0, 3, 0, 2])


def test_rank_two_of_the_fat_tree_names_its_switches() -> None:
    graph = fattree.build(4)
    net = Network(simpy.Environment(), graph, 8e9)
    names = list(net.switches)
    paths = all_shortest_paths(graph, first_host(graph, names[0]), first_host(graph, names[5]))
    assert [names.index(v) for v in paths[2][1:-1]] == [0, 9, 18, 13, 5]


def test_a_label_leads_down_the_path_of_the_same_entropy_value() -> None:
    graph = fattree.build(4)
    env = simpy.Environment()
    net = Network(env, graph, 8e9)
    a, b = ends(graph)
    paths = all_shortest_paths(graph, a, b)
    key = spray_flow_key(3, 9, net.hosts[a].origin.number, net.hosts[b].origin.number)
    net.route_by_label(9, paths, seed=3)
    path_of = entropy_paths(paths, net.switches, key, 3)

    sink = net.hosts[b].receivers[9] = PacketSink(env)
    for label in range(200):
        packet = Packet(0, 100, label, flow_id=9)
        packet.flow_label = label
        net.hosts[a].tx.put(packet)
        env.run()
        visited = [int(str(hop).split("_")[0]) for hop in packet.perhop_time]
        assert [a, *visited, b] == paths[path_of(label)]
    assert sink.packets_received[9] == 200


def test_only_fat_trees_and_rail_fabrics_have_label_routes() -> None:
    graph = leaf_spine.build(2, 2, 1)
    net = Network(simpy.Environment(), graph, 8e9)
    a, b = ends(graph)
    with pytest.raises(ValueError, match="fat tree or a rail fabric"):
        net.route_by_label(0, all_shortest_paths(graph, a, b))


def test_a_packet_without_a_label_says_what_is_missing() -> None:
    graph = fattree.build(4)
    env = simpy.Environment()
    net = Network(env, graph, 8e9)
    a, b = ends(graph)
    net.route_by_label(0, all_shortest_paths(graph, a, b))
    net.hosts[a].tx.put(Packet(0, 100, 0, flow_id=0))
    with pytest.raises(ValueError, match="SwiftRoCE"):
        env.run()
