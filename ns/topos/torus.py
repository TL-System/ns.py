"""One-, two- and three-dimensional tori with one host per switch."""

from itertools import product

import networkx as nx


def build(dim: int, n: int) -> nx.Graph:
    """Build a torus with at least two switches per axis.

    Switch IDs follow lexicographic coordinate order. Host IDs start at n**dim
    in the same order. For n = 2 each switch has one link per axis where Days
    models two parallel cables. For n > 2 there are dim * n**dim switch links.
    """
    if dim not in (1, 2, 3):
        raise ValueError("dim must be 1, 2 or 3")
    if n < 2:
        raise ValueError("n must be at least 2")

    graph = nx.Graph(name=f"torus({dim}, {n})")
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
