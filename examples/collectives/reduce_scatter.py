r"""Ring ReduceScatter: every rank ends with the sum of one block, not of the whole vector.

    ring order:  0 -> 1 -> 2 -> 3 -> 0        all four on one switch, 8 Gbit/s, 0.5 µs per link

Each host (a "rank") has a vector. It is cut into one block per rank (A, B, C, D). In every step
each rank sends one block to the next rank, which adds it to its own copy ("reduce"). The first
block that rank r sends is its own, and then it forwards the block that it has just received and
added to. After 3 steps each block has collected all four contributions on one rank: the one just
before the rank that started with it. So rank 0 ends with the finished B, not A.

Each rank sends 3 blocks of 12,000 bytes, three quarters of the vector. At 8 Gbit/s a byte takes 1
ns, so a step is 12,000 ns to send + 1,000 ns at the switch + 1,000 ns of links + 1,128 ns for the
ACK to return (a rank waits for it before its next send) = 15.128 µs. Three steps: 45.384 µs.

Why 3.128 µs: the switch forwards a frame only when it has all of it, so the last 1,000-byte frame
is sent twice (1 µs). The two links take 1 µs. The ACK (acknowledgment) has 64 bytes, is sent twice
too, and has two links to cross (1.128 µs). `send_recv.py` shows this for a single message.

The output lists the messages of each step, then follows the contributions: which ranks' values each
rank holds for each block at the end. "0123" is the finished sum.

Output:

    step 1:  0->1 A  1->2 B  2->3 C  3->0 D
    step 2:  0->1 D  1->2 A  2->3 B  3->0 C
    step 3:  0->1 C  1->2 D  2->3 A  3->0 B

    contributions held   A      B      C      D
    rank 0               0      0123   023    03
    rank 1               01     1      0123   013
    rank 2               012    12     2      0123
    rank 3               0123   123    23     3

    completion: 45.384 µs

    uv run python examples/collectives/reduce_scatter.py
"""

from itertools import groupby
from typing import cast

import networkx as nx
import simpy

from ns.collectives import Message, ring_reduce_scatter
from ns.collectives.runner import Collective
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.topos.network import Network

BLOCK = 12_000  # bytes


def endpoints(flow: Flow, src: Host, dst: Host) -> tuple[RoCEPacketGenerator, RoCESink]:
    """One RoCE (network card transport) pair per message: line rate, one ACK at the end."""
    sender = RoCEPacketGenerator(src.env, flow, host=src, mtu=1000, rto=0)
    sink = RoCESink(dst.env, host=dst, size=cast(int, flow.size), ack_every_packets=1_000_000)
    return sender, sink


def step_of(messages: list[Message], m: Message) -> int:
    """A message's step is one more than the latest step among those it waits for."""
    return 1 + max((step_of(messages, messages[p]) for p in m.after), default=0)


def main() -> None:
    messages = ring_reduce_scatter(4, size=4 * BLOCK)
    ordered = sorted(messages, key=lambda m: (step_of(messages, m), m.src))

    # held[rank][block] is the set of ranks whose values are in that copy.
    held = [[{rank} for _ in range(4)] for rank in range(4)]
    for step, group in groupby(ordered, key=lambda m: step_of(messages, m)):
        sends = list(group)
        names = [f"{m.src}->{m.dst} {'ABCD'[m.offset // BLOCK]}" for m in sends]
        print(f"step {step}:  " + "  ".join(names))

        # Copy what is on the wire first: all sends of a step happen at once.
        wire = [(m, set(held[m.src][m.offset // BLOCK])) for m in sends]
        for m, values in wire:
            held[m.dst][m.offset // BLOCK] |= values

    print("\ncontributions held   A      B      C      D")
    for rank, blocks in enumerate(held):
        cells = ["".join(str(r) for r in sorted(block)) for block in blocks]
        print(f"rank {rank}               " + "".join(f"{c:7}" for c in cells).rstrip())

    # Now time it: a star with the switch in the middle.
    env = simpy.Environment()
    graph = nx.star_graph(["switch", 0, 1, 2, 3])
    nx.set_node_attributes(graph, "host", "type")
    graph.nodes["switch"]["type"] = "switch"
    net = Network(env, graph, rate=8e9, delay=500e-9)

    run = Collective(net, messages, range(4), roce=endpoints)
    env.run(until=run.done)
    print(f"\ncompletion: {run.completion_time * 1e6:.3f} µs")


if __name__ == "__main__":
    main()
