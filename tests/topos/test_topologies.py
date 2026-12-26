"""Check switch fabrics and their explicit host attachments."""

from collections import Counter

import networkx as nx
import pytest

from ns.topos import leaf_spine, rail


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
