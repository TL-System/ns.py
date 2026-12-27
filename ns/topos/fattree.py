r"""The three-layer fat tree of Al-Fares et al. (SIGCOMM 2008).

A fat tree is built from identical switches with k ports each. It offers many
paths of equal length between two hosts, so that traffic can spread out.

The switches form three layers. At the bottom, edge switches connect the hosts.
Above them, aggregation switches join the edge switches of one pod, which is a
self-contained group. At the top, core switches join the pods. There are:

- k pods, each with k/2 aggregation switches and k/2 edge switches
- k/2 hosts on every edge switch, so k^3/4 hosts in all
- (k/2)^2 core switches, each linked to one aggregation switch in every pod

For k = 4, the core switches and pod 0 look like this. The numbers are node IDs.

    core              0   1             2   3
                       \ /               \ /
    aggregation         4                 5
                        | \             / |
                        |   \         /   |
                        |     \     /     |
                        |       \ /       |
                        |       / \       |
                        |     /     \     |
                        |   /         \   |
                        | /             \ |
    edge                6                 7
                       / \               / \
    host             20   21           22   23

The other three pods look the same, and hang from the same core switches: cores
0 and 1 link to the first aggregation switch of every pod, cores 2 and 3 to the
second.

Node IDs count up from zero: first the core switches, then pod by pod the
aggregation switches followed by the edge switches, and last the hosts, in the
order of their edge switches.
"""

# based on the FNSS datacenter topology implementation

import networkx as nx


def build(k: int) -> nx.Graph:
    """Return a fat tree made of k-port switches, as described in [1]_.

    Each node has these attributes:

    - `type`: "switch" or "host"
    - `layer`: "core", "aggregation", "edge" or "leaf". The nodes in the leaf
      layer are the hosts. The other layers contain switches.
    - `pod`: the pod that holds the node. Core switches have none.

    Each link has a `type`: "core_aggregation" joins a core and an aggregation
    switch, "aggregation_edge" an aggregation and an edge switch, and
    "edge_leaf" an edge switch and a host. Links have no rate or delay.

    Parameters
    ----------
    k: int
        number of ports on each switch. It must be a positive even integer,
        since half the ports of an edge or aggregation switch lead down and
        half lead up.

    Returns
    -------
    topology: a networkx graph

    References
    ----------
    .. [1] M. Al-Fares, A. Loukissas, and A. Vahdat. A scalable, commodity
       data center network architecture. Proceedings of the ACM SIGCOMM 2008
       conference on Data communication (SIGCOMM '08). ACM, New York, NY, USA
       http://doi.acm.org/10.1145/1402958.1402967
    """

    # validate input arguments
    if not isinstance(k, int):
        raise TypeError("k argument must be of int type")
    if k < 1 or k % 2 == 1:
        raise ValueError("k must be a positive even integer")

    topo = nx.Graph()
    topo.name = f"fat_tree_topology({k})"

    # The core switches come first, so their IDs are 0 to (k/2)^2 - 1.
    n_core = (k // 2) ** 2
    topo.add_nodes_from([v for v in range(int(n_core))], layer="core", type="switch")

    # Then each pod takes the next k IDs: aggregation switches, then edge switches.
    for pod in range(k):
        aggr_start_node = topo.number_of_nodes()
        aggr_end_node = aggr_start_node + k // 2
        edge_start_node = aggr_end_node
        edge_end_node = edge_start_node + k // 2

        aggr_nodes = range(aggr_start_node, aggr_end_node)
        edge_nodes = range(edge_start_node, edge_end_node)
        topo.add_nodes_from(aggr_nodes, layer="aggregation", type="switch", pod=pod)
        topo.add_nodes_from(edge_nodes, layer="edge", type="switch", pod=pod)

        # Inside a pod, every aggregation switch links to every edge switch.
        topo.add_edges_from(
            [(u, v) for u in aggr_nodes for v in edge_nodes], type="aggregation_edge"
        )

    # Each core switch reaches every pod once. The cores split into k/2 groups of
    # k/2, and group i links to the i-th aggregation switch of each pod. A pod
    # takes k IDs, so `k * pod` steps to the same position in another pod.
    for core_node in range(n_core):
        for pod in range(k):
            aggr_node = n_core + (core_node // (k // 2)) + (k * pod)
            topo.add_edge(core_node, aggr_node, type="core_aggregation")

    # The hosts come last. Each edge switch gets k/2 of them, in the pod of the
    # switch. The list of edge switches is complete before any host is added.
    for u in [v for v in topo.nodes() if topo.nodes[v]["layer"] == "edge"]:
        leaf_nodes = range(topo.number_of_nodes(), topo.number_of_nodes() + k // 2)
        topo.add_nodes_from(leaf_nodes, layer="leaf", type="host", pod=topo.nodes[u]["pod"])
        topo.add_edges_from([(u, v) for v in leaf_nodes], type="edge_leaf")

    return topo
