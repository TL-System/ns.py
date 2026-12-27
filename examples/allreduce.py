r"""Time a four-rank ring AllReduce over TCP through one switch.

         a     b
          \   /
          switch
          /   \
         c     d

In an AllReduce, every host (a "rank") holds a vector of numbers, and all of
them end up with the sum. In the ring version the ranks pass blocks around the
ring a, b, c, d and back to a: first three steps in which each adds what it
receives to its own block, then three steps that pass the finished blocks on. In
every step each rank sends one block of 4000 bytes.

The links run at 8 Gbit/s, so a block takes at least 4 µs to send. The printed
time, 40.320 µs for six steps, is 6.72 µs per step: propagation, store and
forward at the switch, and TCP's small first window add the rest.

    uv run python examples/allreduce.py
"""

import networkx as nx
import simpy

from ns.collectives import ring_all_reduce
from ns.collectives.runner import Collective
from ns.topos.network import Network


def main() -> None:
    env = simpy.Environment()

    # A star: the switch in the middle and one link to each host.
    hosts = ["a", "b", "c", "d"]
    graph = nx.star_graph(["switch", *hosts])
    graph.add_node("switch", type="switch")
    graph.add_nodes_from(hosts, type="host")

    # Every link: 8 Gbit/s and 100 ns of propagation.
    net = Network(env, graph, rate=8e9, delay=100e-9)

    # Each rank starts with a 16,000-byte vector split into four blocks.
    messages = ring_all_reduce(len(hosts), size=16_000)

    # A message starts when the ones it depends on are done. `run.done` fires
    # when every message has been acknowledged.
    run = Collective(net, messages, hosts)
    env.run(until=run.done)
    print(f"Ring AllReduce completed at {run.completion_time * 1e6:.3f} µs")


if __name__ == "__main__":
    main()
