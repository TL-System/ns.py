r"""A two-tier folded Clos network (RFC 7938, section 3.2.1).

A Clos network builds a large switch out of small ones, in stages. "Folded"
means that traffic goes up to the upper layer and comes down again through the
same switches. Here the lower switches are the leaves and the upper ones are
the spines. Hosts connect to leaves only, and every leaf connects to every
spine. Two hosts on different leaves therefore have one path through each
spine, all of the same length.

With two leaves, two spines and two hosts per leaf, the node IDs are:

    spine          0         1
                   | \     / |
                   |   \ /   |
                   |   / \   |
                   | /     \ |
    leaf           2         3
                  / \       / \
    host         4   5     6   7
"""

from itertools import product

import networkx as nx


def build(leaves: int, spines: int, hosts_per_leaf: int = 1) -> nx.Graph:
    """Connect each leaf to every spine and to its own set of hosts.

    Node IDs start at zero with the spines, then the leaves, then hosts
    grouped by leaf. The fabric has leaves * (spines + hosts_per_leaf) links.

    Each node has a `type`, "switch" or "host", and a `layer`: "spine", "leaf"
    or "host". Each link has a `type`: "leaf_spine" or "host_leaf". Links have
    no rate or delay.

    Parameters
    ----------
    leaves: int
        number of leaf switches, at least 1.
    spines: int
        number of spine switches, at least 1.
    hosts_per_leaf: int
        number of hosts on each leaf switch, at least 1. Defaults to 1.
    """

    if min(leaves, spines, hosts_per_leaf) < 1:
        raise ValueError("leaves, spines and hosts_per_leaf must be positive")

    graph = nx.Graph(name=f"leaf_spine({leaves}, {spines}, {hosts_per_leaf})")

    # The switches take the first IDs: spines, then leaves.
    spine_nodes = range(spines)
    leaf_nodes = range(spines, spines + leaves)
    graph.add_nodes_from(spine_nodes, type="switch", layer="spine")
    graph.add_nodes_from(leaf_nodes, type="switch", layer="leaf")

    # Every leaf links to every spine.
    graph.add_edges_from(product(leaf_nodes, spine_nodes), type="leaf_spine")

    # Each leaf in turn gets the next block of host IDs.
    for leaf in leaf_nodes:
        first = graph.number_of_nodes()
        hosts = range(first, first + hosts_per_leaf)
        graph.add_nodes_from(hosts, type="host", layer="host")
        graph.add_edges_from(((leaf, host) for host in hosts), type="host_leaf")

    return graph
