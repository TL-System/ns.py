"""Check switch fabrics and their explicit host attachments."""

from collections import Counter
from itertools import combinations, product
from math import comb

import networkx as nx
import pytest

from ns.topos import dragonfly, leaf_spine, rail, torus


def check_counts(graph: nx.Graph, switches: int, hosts: int, links: int) -> None:
    assert graph.number_of_nodes() == switches + hosts
    assert graph.number_of_edges() == links
    assert nx.is_connected(graph)
    assert Counter(nx.get_node_attributes(graph, "type").values()) == {
        "switch": switches,
        "host": hosts,
    }
    for node, data in graph.nodes(data=True):
        assert data["layer"]
        if data["type"] == "host":
            assert graph.degree[node] == 1
            assert graph.nodes[next(graph.neighbors(node))]["type"] == "switch"


@pytest.mark.parametrize("leaves,spines,hosts_per_leaf", [(1, 1, 2), (4, 3, 5)])
def test_leaf_spine(leaves: int, spines: int, hosts_per_leaf: int) -> None:
    graph = leaf_spine.build(leaves, spines, hosts_per_leaf)
    hosts = leaves * hosts_per_leaf
    check_counts(graph, leaves + spines, hosts, leaves * spines + hosts)
    layers = nx.get_node_attributes(graph, "layer")
    assert Counter(layers.values()) == {"spine": spines, "leaf": leaves, "host": hosts}
    for node, layer in layers.items():
        if layer == "leaf":
            assert Counter(layers[v] for v in graph[node]) == {
                "spine": spines,
                "host": hosts_per_leaf,
            }


@pytest.mark.parametrize("args", [(0, 2, 1), (2, -1, 1), (2, 2, 0)])
def test_leaf_spine_requires_positive_sizes(args: tuple[int, int, int]) -> None:
    with pytest.raises(ValueError, match="positive"):
        leaf_spine.build(*args)


@pytest.mark.parametrize(
    "gpus,gpus_per_server,nics_per_asw,psws,segments",
    [(8, 2, 2, 2, 2), (128, 8, 64, 64, 1), (512, 8, 64, 64, 1), (24, 4, 2, 3, 3)],
)
def test_rail_segments(
    gpus: int, gpus_per_server: int, nics_per_asw: int, psws: int, segments: int
) -> None:
    graph = rail.build(gpus, gpus_per_server, nics_per_asw, psws)
    asws = segments * gpus_per_server
    check_counts(graph, asws + psws, gpus, asws * psws + gpus)
    spines = {v for v, layer in graph.nodes(data="layer") if layer == "spine"}
    assert len(spines) == psws
    rails = set()
    for gpu in range(gpus):
        server, index = divmod(gpu, gpus_per_server)
        assert graph.nodes[gpu]["type"] == "host"
        assert graph.nodes[gpu]["server"] == server
        assert graph.nodes[gpu]["rail"] == index
        switch = next(graph.neighbors(gpu))
        segment = server // nics_per_asw
        assert graph.nodes[switch]["layer"] == "rail"
        assert graph.nodes[switch]["segment"] == segment
        assert graph.nodes[switch]["rail"] == index
        rails.add(switch)
    assert len(rails) == asws
    for switch in rails:
        assert spines.issubset(graph[switch])


@pytest.mark.parametrize(
    "args,reason",
    [
        ((0, 2, 2, 2), "positive"),
        ((8, 0, 2, 2), "positive"),
        ((8, 2, 0, 2), "positive"),
        ((8, 2, 2, -1), "positive"),
        ((5, 2, 3, 2), "server"),
        ((6, 2, 2, 2), "segment"),
    ],
)
def test_rail_requires_whole_servers_and_segments(
    args: tuple[int, int, int, int], reason: str
) -> None:
    with pytest.raises(ValueError, match=reason):
        rail.build(*args)


@pytest.mark.parametrize("dim", [1, 2, 3])
@pytest.mark.parametrize("n", [2, 3, 5])
def test_torus_cables_and_wraparound(dim: int, n: int) -> None:
    graph = torus.build(dim, n)
    assert not graph.is_multigraph()
    routers = n**dim
    neighbors = dim if n == 2 else 2 * dim
    check_counts(graph, routers, routers, routers * neighbors // 2 + routers)
    distances = nx.single_source_shortest_path_length(graph, 0)
    for switch, point in enumerate(product(range(n), repeat=dim)):
        assert graph.nodes[switch]["type"] == "switch"
        assert graph.degree[switch] == neighbors + 1
        assert distances[switch] == sum(min(i, n - i) for i in point)
        if n == 2:
            for axis in range(dim):
                assert graph.number_of_edges(switch, switch ^ (1 << axis)) == 1


@pytest.mark.parametrize("dim,n", [(0, 3), (4, 3), (1, 1), (2, 0), (3, -1)])
def test_torus_requires_supported_dimensions(dim: int, n: int) -> None:
    with pytest.raises(ValueError, match="dim|at least 2"):
        torus.build(dim, n)


@pytest.mark.parametrize("a,h,p", [(2, 1, 1), (3, 2, 4), (4, 2, 2)])
def test_dragonfly_router_ports_and_group_pairs(a: int, h: int, p: int) -> None:
    # Kim et al. (ISCA 2008), section 3.1. The last case is their Figure 5.
    graph = dragonfly.build(a, h, p)
    groups = a * h + 1
    routers = groups * a
    hosts = routers * p
    links = groups * comb(a, 2) + comb(groups, 2) + hosts
    check_counts(graph, routers, hosts, links)

    pairs = Counter()
    for router, data in graph.nodes(data=True):
        if data["type"] == "host":
            continue
        group = data["group"]
        neighbors = [v for v in graph[router] if graph.nodes[v]["type"] == "switch"]
        peers = [graph.nodes[v]["group"] for v in neighbors]
        assert graph.degree[router] == a - 1 + h + p
        assert len(peers) == a - 1 + h
        assert peers.count(group) == a - 1
        pairs.update((group, peer) for peer in peers if group < peer)
    assert pairs == Counter(combinations(range(groups), 2))


@pytest.mark.parametrize("args", [(1, 1, 1), (4, 0, 1), (4, 1, -1)])
def test_dragonfly_requires_routers_ports_and_hosts(args: tuple[int, int, int]) -> None:
    with pytest.raises(ValueError, match="routers_per_group|positive"):
        dragonfly.build(*args)
