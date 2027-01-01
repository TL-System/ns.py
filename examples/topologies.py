"""Which shape has how many hosts, switches and paths? All builders side by side.

Each function in `ns.topos` returns a NetworkX graph. A `Network` makes devices and links
of it. The program builds five of them, counts their parts, and looks for the two hosts
that are farthest apart.

"Links" counts the links between switches only. "Most hops" is the number of links on
the shortest path between the two farthest hosts, and "paths" the number of different
shortest paths between the first such pair.

Output:

                         hosts  switches  links  most hops  paths
    fat tree, 4 ports       16        20     32          6      4
    leaf-spine, 4 x 4       16         8     16          4      4
    rails, 4 per server     16         8     16          4      4
    torus, 4 x 4            16        16     32          6     24
    Dragonfly, 5 groups     20        20     40          5      2

    uv run python examples/topologies.py
"""

import networkx as nx

from ns.topos import dragonfly, fattree, leaf_spine, rail, torus

SHAPES = {
    "fat tree, 4 ports": fattree.build(4),
    "leaf-spine, 4 x 4": leaf_spine.build(leaves=4, spines=4, hosts_per_leaf=4),
    "rails, 4 per server": rail.build(gpus=16, gpus_per_server=4, nics_per_asw=4, psws=4),
    "torus, 4 x 4": torus.build(dim=2, n=4),
    "Dragonfly, 5 groups": dragonfly.build(
        routers_per_group=4, global_ports_per_router=1, hosts_per_router=1
    ),
}


def main() -> None:
    print(f"{'':20} hosts  switches  links  most hops  paths")
    for name, graph in SHAPES.items():
        hosts = [node for node, kind in graph.nodes(data="type") if kind == "host"]
        links = sum(u not in hosts and v not in hosts for u, v in graph.edges)
        hops = {
            (a, b): length
            for a, lengths in nx.all_pairs_shortest_path_length(graph)
            for b, length in lengths.items()
            if a in hosts and b in hosts
        }
        most = max(hops.values())
        src, dst = min(pair for pair, length in hops.items() if length == most)
        paths = len(list(nx.all_shortest_paths(graph, src, dst)))
        print(f"{name:20} {len(hosts):5} {len(graph) - len(hosts):9} {links:6} {most:10} {paths:6}")


if __name__ == "__main__":
    main()
