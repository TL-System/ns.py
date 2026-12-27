"""Sort the nodes of a topology in the order in which Days numbers them.

Simulations have many ties: two packets that arrive in the same nanosecond, or
two paths that are equally short. Something has to decide who goes first, and in
Days, a simulator written in Rust, that is often the number of a node. Sorting by
the keys below gives the same order here, whatever the nodes are called.
"""

from collections.abc import Hashable

import networkx as nx

# From the bottom of a fat tree to its top.
TIERS = {"edge": 0, "aggregation": 1, "core": 2}


def name_key(node: Hashable) -> tuple[bool, int | str]:
    """Sort key for node names: integers by value, then all others as text.

    Python cannot compare 3 with "s", and one graph may hold both kinds.
    """
    return (False, node) if isinstance(node, int) else (True, str(node))


def switch_key(graph: nx.Graph, switch: Hashable) -> tuple[int, tuple[bool, int | str]]:
    """Sort key for switches: by tier, then by name.

    The `layer` attribute of a node gives its tier. A layer that is not listed,
    or none at all, counts as the lowest tier.
    """
    layer = graph.nodes[switch].get("layer")
    return TIERS.get(layer, 0), name_key(switch)
