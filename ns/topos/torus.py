"""One-, two- and three-dimensional tori with one host per switch."""

from itertools import product

import networkx as nx


def build(dim: int, n: int) -> nx.Graph:
    """Build a torus with n switches per axis and dim * n**dim switch links.

    Switch IDs follow lexicographic coordinate order. Host IDs start at n**dim
    in the same order. For n of 1 or 2 a MultiGraph keeps each axis's loops
    or parallel cables. Node paths still describe distinct sequences of hops.
    """
    if dim not in (1, 2, 3):
        raise ValueError("dim must be 1, 2 or 3")
    if n < 1:
        raise ValueError("n must be positive")

    graph = nx.MultiGraph() if n <= 2 else nx.Graph()
    graph.name = f"torus({dim}, {n})"
    points = product(range(n), repeat=dim)
    switches = {point: i for i, point in enumerate(points)}
    hosts = range(len(switches), 2 * len(switches))
    graph.add_nodes_from(switches.values(), type="switch", layer="router")
    graph.add_nodes_from(hosts, type="host", layer="host")
    graph.add_edges_from(zip(switches.values(), hosts), type="host_router")

    # One forward cable per axis also supplies the next switch's backward link.
    for point, switch in switches.items():
        for axis in range(dim):
            neighbor = list(point)
            neighbor[axis] = (point[axis] + 1) % n
            graph.add_edge(switch, switches[tuple(neighbor)], type="torus", axis=axis)

    return graph
