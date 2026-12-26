"""A two-tier folded Clos network (RFC 7938, section 3.2.1)."""

from itertools import product

import networkx as nx


def build(leaves: int, spines: int, hosts_per_leaf: int = 1) -> nx.Graph:
    """Connect each leaf to every spine and to its own set of hosts.

    Node IDs start at zero with the spines, then the leaves, then hosts
    grouped by leaf. The fabric has leaves * (spines + hosts_per_leaf) links.
    """
    if min(leaves, spines, hosts_per_leaf) < 1:
        raise ValueError("leaves, spines and hosts_per_leaf must be positive")

    graph = nx.Graph(name=f"leaf_spine({leaves}, {spines}, {hosts_per_leaf})")
    spine_nodes = range(spines)
    leaf_nodes = range(spines, spines + leaves)
    graph.add_nodes_from(spine_nodes, type="switch", layer="spine")
    graph.add_nodes_from(leaf_nodes, type="switch", layer="leaf")
    graph.add_edges_from(product(leaf_nodes, spine_nodes), type="leaf_spine")

    for leaf in leaf_nodes:
        first = graph.number_of_nodes()
        hosts = range(first, first + hosts_per_leaf)
        graph.add_nodes_from(hosts, type="host", layer="host")
        graph.add_edges_from(((leaf, host) for host in hosts), type="host_leaf")

    return graph
