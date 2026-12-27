"""Sort the nodes of a topology in the order in which Days numbers them.

Simulations have many ties: two packets that arrive in the same nanosecond, or
two paths that are equally short. Something has to decide who goes first, and in
Days, a simulator written in Rust, that is often the number of a node. Sorting by
the keys below gives the same order here, whatever the nodes are called.
"""

from collections.abc import Hashable
from numbers import Integral

import networkx as nx

# From the bottom of a fat tree to its top.
TIERS = {"edge": 0, "aggregation": 1, "core": 2}


def name_key(node: Hashable) -> tuple[bool, int | str]:
    """Sort key for node names: integers by value, then all others as text.

    Python cannot compare 3 with "s", and one graph may hold both kinds.
    """
    return (False, int(node)) if isinstance(node, Integral) else (True, str(node))


def switch_key(graph: nx.Graph, switch: Hashable) -> tuple[int, tuple[bool, int | str]]:
    """Sort key for switches: by tier, then by name.

    The `layer` attribute of a node gives its tier. A layer that is not listed,
    or none at all, counts as the lowest tier.
    """
    layer = graph.nodes[switch].get("layer")
    return TIERS.get(layer, 0), name_key(switch)


def sort_nodes(graph: nx.Graph) -> tuple[list[Hashable], list[Hashable]]:
    """Return the hosts and the switches of a graph, each in Days' order.

    Switches go by tier, then by name. Hosts go by slot, so that the first host
    of every switch comes before any second one, then by name. A slot is a host's
    place among the hosts of its edge switch (in a fat tree) or router (in a
    Dragonfly). In other graphs all hosts have slot 0 and simply go by name.
    """
    kinds = nx.get_node_attributes(graph, "type")

    switches = [node for node in graph if kinds[node] == "switch"]
    switches.sort(key=lambda s: switch_key(graph, s))

    slots = {}
    for s in switches:
        if graph.nodes[s].get("layer") in ("edge", "router"):
            rack = [node for node in graph[s] if kinds[node] == "host"]
            slots.update({h: i for i, h in enumerate(sorted(rack, key=name_key))})

    hosts = [node for node in graph if kinds[node] == "host"]
    hosts.sort(key=lambda h: (slots.get(h, 0), name_key(h)))
    return hosts, switches
