r"""Double tree AllReduce: few steps, so it wins for small vectors. Sent whole, large ones take long.

    tree of stripe 0:    0           tree of stripe 1:    7          (8 ranks, one switch,
    (first half of       |           (second half,        |           8 Gbit/s, 0.5 µs per
     the vector)         4            mirrored)           3           link)
                       /   \                            /   \
                      2     6                          5     1
                     / \   / \                        / \   / \
                    1   3 5   7                      6   4 2   0

In an AllReduce every host (a "rank") has a vector, and all end up with the sum. The vector is cut
in two halves. Each half is added up along its own tree toward the root and then sent back down the
same edges. The second tree is the first one mirrored, so ranks that relay in one tree are leaves in
the other and no rank does all the work.

ns.py simplifies: a rank forwards a half only when all of it has arrived. Real libraries cut each
half into small pieces that follow one another ("pipelining"), so that all levels of the tree work
at the same time.

A ring AllReduce needs 2 x (8 - 1) = 14 steps, the tree only 6 hops in a row (3 up, 3 down). But
each tree message is half the vector, a ring message only one eighth, and the two children of a rank
share one link. With S bytes at 1 ns each, a ring takes 14 x (S/8 ns + 3.128 µs), where 3.128 µs is
the switch, the links and the ACK.

Why 3.128 µs: the switch forwards a frame only when it has all of it, so the last 1,000-byte frame
is sent twice (1 µs). The two links take 1 µs. The ACK (acknowledgment) has 64 bytes, is sent twice
too, and has two links to cross (1.128 µs). `send_recv.py` shows this for a single message.

The tree's large-vector time is about ten times S/2 ns: five halves in a row up (two children per
level, except below the root), and five down. So the fixed cost per step decides for small vectors
and the bytes for large ones. With pipelining the tree could come close to the ring there: a rank
sends at most 2 vectors in all, in the ring 1.75.

The output shows the messages of one stripe, then the completion time of both algorithms.

Output:

    stripe 0 upward:   1->2  2->4  3->2  4->0  5->6  6->4  7->6
    stripe 0 downward: 0->4  2->3  2->1  4->6  4->2  6->7  6->5

    vector (bytes)   double tree (µs)   ring (µs)
              8000             53.448      57.792
             80000            413.448     183.792
            800000           4013.448    1443.792

    uv run python examples/collectives/double_tree.py
"""

from typing import cast

import networkx as nx
import simpy

from ns.collectives import Message, double_tree_all_reduce, ring_all_reduce
from ns.collectives.runner import Collective
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.topos.network import Network


def endpoints(flow: Flow, src: Host, dst: Host) -> tuple[RoCEPacketGenerator, RoCESink]:
    """One RoCE (network card transport) pair per message: line rate, one ACK at the end."""
    sender = RoCEPacketGenerator(src.env, flow, host=src, mtu=1000, rto=0)
    sink = RoCESink(dst.env, host=dst, size=cast(int, flow.size), ack_every_packets=1_000_000)
    return sender, sink


def run_time(messages: list[Message]) -> float:
    """Run a schedule over an eight-host star and return the completion time in seconds."""
    env = simpy.Environment()
    graph = nx.star_graph(["switch", *range(8)])
    nx.set_node_attributes(graph, "host", "type")
    graph.nodes["switch"]["type"] = "switch"
    net = Network(env, graph, rate=8e9, delay=500e-9)

    run = Collective(net, messages, range(8), roce=endpoints)
    env.run(until=run.done)
    return run.completion_time


def main() -> None:
    # A message with `reduce` set goes up the tree, one without it comes down.
    tree = double_tree_all_reduce(8, size=8_000)
    for label, up in (("upward:  ", True), ("downward:", False)):
        edges = [f"{m.src}->{m.dst}" for m in tree if m.channel == 0 and m.reduce == up]
        print(f"stripe 0 {label} " + "  ".join(edges))

    print("\nvector (bytes)   double tree (µs)   ring (µs)")
    for size in (8_000, 80_000, 800_000):
        trees = run_time(double_tree_all_reduce(8, size))
        ring = run_time(ring_all_reduce(8, size))
        print(f"{size:14} {trees * 1e6:18.3f} {ring * 1e6:11.3f}")


if __name__ == "__main__":
    main()
