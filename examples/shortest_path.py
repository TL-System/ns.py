r"""A shortest path is the one with the fewest links, however slow those links are.

                  1 Gbit/s
    a --- s1 ---------------- s2 --- b
           \                  /
            +------ s3 ------+          (every other link: 8 Gbit/s)

`routing.shortest_path` returns one path with the fewest links and looks at
nothing else: not at the rates, the delays or the load. Here it takes the direct
link from s1 to s2, three links in all, and passes by the four-link detour
through s3 that is eight times as fast. `Network` never chooses a path by itself:
you give each flow one with `net.route`, and `Collective` calls `shortest_path`
for you, once for each pair of ranks.

Host a sends 100 packets of 1000 bytes, one every microsecond. A packet takes
1 µs on an 8 Gbit/s link and 8 µs on the 1 Gbit/s link, and there is no
propagation delay. On the short path, the packets queue at s1: the last one
leaves s1 at 1 + 100 * 8 = 801 µs and arrives 1 µs later. On the detour nothing
waits: the last packet starts at 99 µs and crosses four links, 1 µs each.

Output:
    Path             Links   Last arrival (µs)
    a-s1-s2-b            3                 802
    a-s1-s3-s2-b         4                 103

    uv run python examples/shortest_path.py
"""

import networkx as nx
import simpy

from ns.packet.constant import ConstantSource
from ns.packet.sink import PacketSink
from ns.topos.network import Network
from ns.topos.routing import shortest_path


def build() -> nx.Graph:
    """Two hosts, a direct slow link between their switches and a fast detour."""
    graph = nx.Graph()
    graph.add_nodes_from(["a", "b"], type="host")
    graph.add_nodes_from(["s1", "s2", "s3"], type="switch")

    # Links without a `rate` of their own get the rate of the `Network`.
    graph.add_edges_from([("a", "s1"), ("s1", "s3"), ("s3", "s2"), ("s2", "b")])
    graph.add_edge("s1", "s2", rate=1e9)  # bits/s
    return graph


def run(graph: nx.Graph, path: list[str]) -> float:
    """Send 100 packets along `path` and return the last arrival time in seconds."""
    env = simpy.Environment()
    net = Network(env, graph, rate=8e9)  # bits/s, one byte per nanosecond
    net.route(0, path)
    net.hosts["b"].receivers[0] = sink = PacketSink(env)

    # 1000 bytes every microsecond fill an 8 Gbit/s link exactly.
    ConstantSource(net.hosts["a"], packet_size=1000, interval=1e-6, size=100_000)
    env.run()
    return sink.last_arrival[0]


def main() -> None:
    graph = build()
    shortest = shortest_path(graph, "a", "b")

    # A path is only a list of nodes, so you can also write one yourself.
    detour = ["a", "s1", "s3", "s2", "b"]

    print("Path             Links   Last arrival (µs)")
    for path in (shortest, detour):
        arrival = run(graph, path)
        print(f"{'-'.join(path):<15} {len(path) - 1:>6} {arrival * 1e6:>19.0f}")


if __name__ == "__main__":
    main()
