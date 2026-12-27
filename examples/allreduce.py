"""Time a four-rank ring AllReduce over TCP through one switch.

uv run --locked python examples/allreduce.py
"""

import networkx as nx
import simpy

from ns.collectives import ring_all_reduce
from ns.collectives.runner import Collective
from ns.topos.network import Network


def main() -> None:
    env = simpy.Environment()
    hosts = ["a", "b", "c", "d"]
    graph = nx.star_graph(["switch", *hosts])
    graph.add_node("switch", type="switch")
    graph.add_nodes_from(hosts, type="host")
    net = Network(env, graph, rate=8e9, delay=100e-9)

    # Each rank starts with a 16,000-byte vector split into four blocks.
    messages = ring_all_reduce(len(hosts), size=16_000)
    run = Collective(net, messages, hosts)
    env.run(until=run.done)
    print(f"Ring AllReduce completed at {run.completion_time * 1e6:.3f} µs")


if __name__ == "__main__":
    main()
