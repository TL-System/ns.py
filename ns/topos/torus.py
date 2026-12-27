"""One-, two- and three-dimensional tori with one host per switch.

A torus is a grid whose edges wrap around: the last switch of a row links back
to the first. In one dimension it is a ring. Every switch has a coordinate
along each axis, from 0 to n - 1.

With dim = 2 and n = 3 the switches, shown by node ID, form this grid. Each row
and each column also closes into a ring, which the dotted lines stand for.

        :     :     :
    .. 0 --- 1 --- 2 ..
       |     |     |
    .. 3 --- 4 --- 5 ..
       |     |     |
    .. 6 --- 7 --- 8 ..
       :     :     :

Each switch also has a host of its own, not drawn. The host of switch i has
the node ID n**dim + i.
"""

from itertools import product

import networkx as nx


def build(dim: int, n: int) -> nx.Graph:
    """Build a torus with at least two switches per axis.

    Switch IDs follow lexicographic coordinate order. Host IDs start at n**dim
    in the same order. For n = 2 the two neighbors along an axis are the same
    switch, so each switch has one link per axis where Days, a simulator written
    in Rust, models two parallel cables. For n > 2 there are dim * n**dim
    switch links.

    "Lexicographic" order compares coordinates from axis 0 on, so the last axis
    changes fastest.

    Each node has a `type`, "switch" or "host", and a `layer`: "router" for a
    switch, "host" for a host. A link between switches has `type` "torus" and an
    `axis`, counted from 0. A host link has `type` "host_router". Links have no
    rate or delay.

    Parameters
    ----------
    dim: int
        number of axes: 1, 2 or 3.
    n: int
        number of switches along each axis, at least 2.
    """

    if dim not in (1, 2, 3):
        raise ValueError("dim must be 1, 2 or 3")
    if n < 2:
        raise ValueError("n must be at least 2")

    graph = nx.Graph(name=f"torus({dim}, {n})")

    # Number the switches in the order of their coordinates.
    points = product(range(n), repeat=dim)
    switches = {point: i for i, point in enumerate(points)}

    # One host per switch, with IDs in a second block of the same size.
    hosts = range(len(switches), 2 * len(switches))
    graph.add_nodes_from(switches.values(), type="switch", layer="router")
    graph.add_nodes_from(hosts, type="host", layer="host")
    graph.add_edges_from(zip(switches.values(), hosts), type="host_router")

    # One forward cable per axis also supplies the next switch's backward link.
    # The modulo makes the last switch of an axis wrap around to the first.
    for point, switch in switches.items():
        for axis in range(dim):
            neighbor = list(point)
            neighbor[axis] = (point[axis] + 1) % n
            graph.add_edge(switch, switches[tuple(neighbor)], type="torus", axis=axis)

    return graph
