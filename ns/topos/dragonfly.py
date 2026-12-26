"""Maximum-size Dragonfly from Kim et al. (ISCA 2008), section 3.1."""

from itertools import combinations

import networkx as nx


def build(
    routers_per_group: int, global_ports_per_router: int, hosts_per_router: int = 1
) -> nx.Graph:
    """Connect groups of fully meshed routers with one link per group pair.

    There are routers_per_group * global_ports_per_router + 1 groups.
    Routers are numbered by group, then hosts by router. Both carry the
    zero-based group ID. Equal-hop paths between groups may cross two global
    links, so ECMP over them differs from the minimal routing of Kim et al.
    """
    if routers_per_group < 2:
        raise ValueError("routers_per_group must be at least 2")
    if min(global_ports_per_router, hosts_per_router) < 1:
        raise ValueError("Global port and host counts per router must be positive")

    a, h = routers_per_group, global_ports_per_router
    groups = a * h + 1
    graph = nx.Graph(name=f"dragonfly({a}, {h}, {hosts_per_router})")
    for group in range(groups):
        routers = range(group * a, (group + 1) * a)
        graph.add_nodes_from(routers, type="switch", layer="router", group=group)
        graph.add_edges_from(combinations(routers, 2), type="local")

    # Number each group's peers in order, skipping itself. For left < right
    # the peer indices are right - 1 and left. Each router takes h peers.
    for left, right in combinations(range(groups), 2):
        src = left * a + (right - 1) // h
        dst = right * a + left // h
        graph.add_edge(src, dst, type="global")

    for router in range(groups * a):
        first = graph.number_of_nodes()
        hosts = range(first, first + hosts_per_router)
        graph.add_nodes_from(hosts, type="host", layer="host", group=router // a)
        graph.add_edges_from(((router, host) for host in hosts), type="host_router")

    return graph
