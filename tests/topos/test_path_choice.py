"""Public host paths, independent of graph construction and flow order."""

import json
from collections import Counter
from itertools import combinations, pairwise, permutations

import networkx as nx
import pytest

from ns.flow.flow import Flow
from ns.topos import dragonfly, fattree, leaf_spine, rail, torus
from ns.topos.order import switch_key
from ns.topos.routing import all_shortest_paths, ecmp, shortest_path
from ns.topos.utils import generate_fib
from scripts.days_reference import FIXTURES


def hosts(graph: nx.Graph) -> list[int]:
    return [v for v, kind in graph.nodes(data="type") if kind == "host"]


@pytest.mark.parametrize(
    "graph",
    [
        leaf_spine.build(3, 4, 2),
        torus.build(2, 4),
        torus.build(3, 2),
        dragonfly.build(3, 2),
        rail.build(8, 2, 2, 3),
        fattree.build(4),
    ],
    ids=["leaf-spine", "torus", "torus-n2", "dragonfly", "rail", "fat-tree"],
)
def test_host_routes_use_only_shortest_paths(graph: nx.Graph) -> None:
    for src, dst in combinations(hosts(graph), 2):
        paths = all_shortest_paths(graph, src, dst)
        hops = nx.shortest_path_length(graph, src, dst)
        for path in paths:
            assert (path[0], path[-1]) == (src, dst)
            assert nx.is_simple_path(graph, path)
            assert len(path) - 1 == hops
        assert shortest_path(graph, src, dst) in paths
        assert ecmp(paths, flow_id=37, seed=5) in paths


def test_attached_hosts_do_not_change_the_path_between_switches() -> None:
    """Days searches the switches alone."""
    scenario = json.loads((FIXTURES / "shortest_path.json").read_text())["scenario"]
    switches = nx.Graph(scenario["edges"])
    graph = switches.copy()
    for switch in switches:
        # Hosts 16 to 47, two on each of the switches 0 to 15.
        for host in (16 + 2 * switch, 17 + 2 * switch):
            graph.add_node(host, type="host")
            graph.add_edge(host, switch)

    for src, dst in permutations(switches, 2):
        between = shortest_path(switches, src, dst)
        assert shortest_path(graph, 16 + 2 * src, 17 + 2 * dst) == [
            16 + 2 * src,
            *between,
            17 + 2 * dst,
        ]


def test_fat_tree_paths_do_not_depend_on_its_own_numbering() -> None:
    """Days numbers a fat tree from the edge up, `fattree.build` from the core down."""
    graph = fattree.build(4)
    switches = graph.subgraph(v for v, kind in graph.nodes(data="type") if kind == "switch")
    edge_up = sorted(switches, key=lambda s: switch_key(graph, s))
    assert [graph.nodes[s]["layer"] for s in edge_up[::8]] == ["edge", "aggregation", "core"]

    numbers = {switch: i for i, switch in enumerate(edge_up)}
    plain = nx.Graph((numbers[a], numbers[b]) for a, b in switches.edges)
    for src, dst in permutations(hosts(graph), 2):
        path = shortest_path(graph, src, dst)
        inner = [numbers[s] for s in path[1:-1]]
        assert inner == shortest_path(plain, inner[0], inner[-1])


def test_fattree_search_matches_paths_through_each_switch_at_k4() -> None:
    # Al-Fares et al. (SIGCOMM 2008), §§2.2 and 3.1. A shared edge gives one
    # path, a shared pod one per aggregation switch, otherwise one per core.
    graph = fattree.build(4)
    for src, dst in permutations(hosts(graph), 2):
        left = next(graph.neighbors(src))
        right = next(graph.neighbors(dst))
        if left == right:
            expected = [[src, left, dst]]
        elif graph.nodes[left]["pod"] == graph.nodes[right]["pod"]:
            expected = [
                [src, left, agg, right, dst] for agg in nx.common_neighbors(graph, left, right)
            ]
            assert len(expected) == 2
        else:
            expected = []
            for core in range(4):
                (up,) = nx.common_neighbors(graph, left, core)
                (down,) = nx.common_neighbors(graph, right, core)
                expected.append([src, left, up, core, down, right, dst])
        assert all_shortest_paths(graph, src, dst) == sorted(expected)


def test_rail_routes_follow_gpu_attachments_and_work_with_the_fib() -> None:
    graph = rail.build(8, 2, 2, 2)
    # GPU 2 shares GPU 0's rail switch. GPU 1 is in the same server on a
    # different rail. GPU 4 has the same rail index in a different segment.
    assert all_shortest_paths(graph, 0, 2) == [[0, 12, 2]]
    assert all_shortest_paths(graph, 0, 1) == [[0, 12, 16, 13, 1], [0, 12, 17, 13, 1]]
    paths = all_shortest_paths(graph, 0, 4)
    assert paths == [[0, 12, 16, 14, 4], [0, 12, 17, 14, 4]]
    path = ecmp(paths, flow_id=17, seed=7)
    generate_fib(graph, {17: Flow(17, 0, 4, path=path)}, tcp=True)
    for a, b in pairwise(path):
        assert graph.nodes[a]["flow_to_nexthop"][17] == b
        assert graph.nodes[b]["flow_to_nexthop"][10017] == a


def test_routes_are_independent_of_link_order() -> None:
    graph = leaf_spine.build(2, 4)
    src, dst = hosts(graph)
    other = nx.Graph()
    other.add_edges_from(reversed(list(graph.edges)))
    paths = all_shortest_paths(graph, src, dst)
    assert shortest_path(other, src, dst) == shortest_path(graph, src, dst)
    assert all_shortest_paths(other, src, dst) == paths


def test_ecmp_uses_contiguous_hash_regions_and_a_seed() -> None:
    paths = all_shortest_paths(fattree.build(4), 20, 35)
    first = [ecmp(paths, fid, seed=7) for fid in range(64)]
    # Pin the core IDs so a process-dependent hash cannot pass on a replay.
    assert [path[3] for path in first[:12]] == [2, 2, 3, 3, 3, 2, 1, 1, 2, 2, 0, 2]
    assert first == [ecmp(paths, fid, seed=7) for fid in range(64)]
    assert first != [ecmp(paths, fid, seed=8) for fid in range(64)]
    # RFC 2992 §2.1. Each half of the key space splits into two quarters.
    for fid, path in enumerate(first):
        assert ecmp(paths[:2], fid, seed=7) == paths[paths.index(path) // 2]


@pytest.mark.parametrize(
    "graph,src,dst,count",
    [(fattree.build(4), 20, 35, 4), (rail.build(8, 2, 2, 3), 0, 4, 3)],
)
def test_ecmp_spreads_flows_across_all_paths(
    graph: nx.Graph, src: int, dst: int, count: int
) -> None:
    paths = all_shortest_paths(graph, src, dst)
    expected = 4096
    loads = Counter(tuple(ecmp(paths, fid, seed=11)) for fid in range(expected * count))
    assert len(loads) == count
    for path in paths:
        assert loads[tuple(path)] == pytest.approx(expected, rel=0.06)


def test_unreachable_hosts_and_empty_path_set() -> None:
    graph = nx.empty_graph(2)
    with pytest.raises(nx.NetworkXNoPath):
        shortest_path(graph, 0, 1)
    with pytest.raises(nx.NetworkXNoPath):
        all_shortest_paths(graph, 0, 1)
    with pytest.raises(ValueError, match="path"):
        ecmp([], flow_id=1)
