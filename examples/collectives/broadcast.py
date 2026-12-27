r"""Ring broadcast: the root's vector is handed from rank to rank until all have it.

    rank 0 ---+                       the messages with root 0 and 4 ranks:
    rank 1 ---+--- switch             0 -> 1, then 1 -> 2, then 2 -> 3
    ...       |   8 Gbit/s,
    rank n-1 -+   0.5 µs per link

A "rank" is one of the hosts that take part. Each rank can forward the vector only when all of it
has arrived, because it is not cut into pieces that could follow one another around the ring. So the
n - 1 messages happen strictly one after the other, and only one link pair is busy at any time.

At 8 Gbit/s a byte takes 1 ns. One hop of S = 48,000 bytes through the switch arrives after S +
2,000 ns = 50 µs (sending, the last 1,000-byte frame again at the switch, two links of 0.5 µs).
Every later hop takes 64 ns more, because the rank first sends the 64-byte ACK (acknowledgment) for
what it received, over the same link. So rank k has the vector after k x 50 µs + (k - 1) x 0.064 µs,
and the last ACK, 1.128 µs after that, ends the collective: for 4 ranks, 150.128 + 1.128 = 151.256
µs. The time grows with the number of hops, n - 1: about 50 µs more for every further rank.

The output shows the chain for 4 ranks (who sends to whom and when the vector is there), and the
completion time for 2, 4 and 8 ranks.

Output:

    4 ranks, root 0:
      0 -> 1 arrives at   50.000 µs
      1 -> 2 arrives at  100.064 µs
      2 -> 3 arrives at  150.128 µs

    ranks   completion (µs)
        2            51.128
        4           151.256
        8           351.512

    uv run python examples/collectives/broadcast.py
"""

from typing import cast

import networkx as nx
import simpy

from ns.collectives import Message, ring_broadcast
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


def broadcast(ranks: int) -> tuple[list[Message], Collective]:
    """Run a 48,000-byte broadcast from rank 0 on a star with one host per rank."""
    env = simpy.Environment()

    # A star with the switch in the middle. The hosts are numbered like the ranks.
    graph = nx.star_graph(["switch", *range(ranks)])
    nx.set_node_attributes(graph, "host", "type")
    graph.nodes["switch"]["type"] = "switch"
    net = Network(env, graph, rate=8e9, delay=500e-9)

    messages = ring_broadcast(ranks, size=48_000, root=0)
    run = Collective(net, messages, range(ranks), roce=endpoints)
    env.run(until=run.done)
    return messages, run


def main() -> None:
    # The chain, hop by hop. `received` holds the time each message has fully arrived.
    print("4 ranks, root 0:")
    messages, run = broadcast(4)
    for m in messages:
        print(
            f"  {m.src} -> {m.dst} arrives at {cast(float, run.received[m.id].value) * 1e6:8.3f} µs"
        )

    # The same broadcast on more and fewer ranks.
    print("\nranks   completion (µs)")
    for ranks in (2, 4, 8):
        print(f"{ranks:5} {broadcast(ranks)[1].completion_time * 1e6:17.3f}")


if __name__ == "__main__":
    main()
