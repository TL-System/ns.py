"""Maximum-size Dragonfly from Kim et al. (ISCA 2008), section 3.1.

A Dragonfly has two levels. Routers form groups, and inside a group every
router links to every other one. Seen from outside, a group acts like one big
router: every pair of groups is joined by one "global" link. A router is a
switch.

Each router has h ports for global links, so a group of a routers has a * h of
them, enough to reach a * h other groups. "Maximum size" means that all are
used: there are a * h + 1 groups.

With a = 2, h = 1 and one host per router, there are three groups. The numbers
are router IDs:

    group 0      group 1      group 2
     0 --- 1      2 --- 3      4 --- 5

    global links: 0-2, 1-4, 3-5

Router i also has one host, with the node ID 6 + i.
"""

from itertools import combinations

import networkx as nx


def build(
    routers_per_group: int, global_ports_per_router: int, hosts_per_router: int = 1
) -> nx.Graph:
    """Connect groups of fully meshed routers with one link per group pair.

    There are routers_per_group * global_ports_per_router + 1 groups.
    Routers are numbered by group, then hosts by router. Both carry the
    zero-based group ID. Equal-hop paths between groups may cross two global
    links, so ECMP (equal-cost multipath, which spreads flows over all paths
    with the fewest hops) over them differs from the minimal routing of Kim et
    al., which uses only the one global link between the two groups.

    Each node has a `type`, "switch" or "host", a `layer`, "router" or "host",
    and the `group` it belongs to. Each link has a `type`: "local" inside a
    group, "global" between groups, or "host_router". Links have no rate or
    delay.

    Parameters
    ----------
    routers_per_group: int
        routers in each group, a, at least 2.
    global_ports_per_router: int
        global links on each router, h, at least 1.
    hosts_per_router: int
        hosts on each router, at least 1. Defaults to 1.
    """

    if routers_per_group < 2:
        raise ValueError("routers_per_group must be at least 2")
    if min(global_ports_per_router, hosts_per_router) < 1:
        raise ValueError("Global port and host counts per router must be positive")

    a, h = routers_per_group, global_ports_per_router
    groups = a * h + 1
    graph = nx.Graph(name=f"dragonfly({a}, {h}, {hosts_per_router})")

    # Each group takes the next a router IDs and is a full mesh.
    for group in range(groups):
        routers = range(group * a, (group + 1) * a)
        graph.add_nodes_from(routers, type="switch", layer="router", group=group)
        graph.add_edges_from(combinations(routers, 2), type="local")

    # Join every pair of groups. Number each group's peers in order, skipping
    # itself. For left < right the peer indices are right - 1 and left. Each
    # router takes h peers in turn: peers 0 to h - 1 go to the first router of
    # the group, the next h to the second, and so on.
    for left, right in combinations(range(groups), 2):
        src = left * a + (right - 1) // h
        dst = right * a + left // h
        graph.add_edge(src, dst, type="global")

    # The hosts follow all the routers, in router order.
    for router in range(groups * a):
        first = graph.number_of_nodes()
        hosts = range(first, first + hosts_per_router)
        graph.add_nodes_from(hosts, type="host", layer="host", group=router // a)
        graph.add_edges_from(((router, host) for host in hosts), type="host_router")

    return graph
