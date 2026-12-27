r"""Halving and doubling AllReduce: as few bytes as the ring, in 2 x log2(ranks) steps.

    ranks 0, 1, 2, 3 (, ...) on one switch       8 Gbit/s (1 ns per byte), 0.5 µs per link

In an AllReduce every host (a "rank") has a vector, and all end up with the sum. The ranks work in
pairs that change from step to step: rank r first talks to rank r XOR 1 (the rank with the lowest
bit flipped), then to r XOR 2, and so on. In the first half each partner keeps one half of the range
it is working on and sends the other half, to be added there, so the range halves at every step. The
second half runs the same pairs backwards and copies the finished ranges, which double until every
rank has the whole sum. The number of ranks must be a power of two.

With n ranks and S bytes each rank sends S/2 + S/4 + ... + S/n to reduce and the same again to
spread, 2 x S x (n - 1) / n in all. A ring sends exactly as much, but in 2 x (n - 1) steps instead
of 2 x log2(n). Every step costs a fixed time (here 1 µs at the switch, 1 µs of links and 1.128 µs
for the ACK: 3.128 µs) plus the bytes at 1 ns each. So the ring loses the more time the more ranks
there are: (steps x 3.128 µs) + 2 x S x (n - 1) / n ns.

Why 3.128 µs: the switch forwards a frame only when it has all of it, so the last 1,000-byte frame
is sent twice (1 µs). The two links take 1 µs. The ACK (acknowledgment) has 64 bytes, is sent twice
too, and has two links to cross (1.128 µs). `send_recv.py` shows this for a single message.

For 16,000 bytes and 16 ranks: 8 steps x 3.128 + 30 = 55.024 µs, against 30 x 3.128 + 30 = 123.840
µs.

Output:

    4 ranks, 16000 bytes, the messages of rank 0:
      step 1: to rank 1, bytes 8000..16000
      step 2: to rank 2, bytes 4000..8000
      step 3: to rank 2, bytes 0..4000
      step 4: to rank 1, bytes 0..8000

    ranks   steps HD   HD (µs)   steps ring   ring (µs)
        4          4    36.512            6    42.768
        8          6    46.768           14    71.792
       16          8    55.024           30   123.840

    uv run python examples/collectives/halving_doubling.py
"""

from typing import cast

import networkx as nx
import simpy

from ns.collectives import Message, halving_doubling_all_reduce, ring_all_reduce
from ns.collectives.runner import Collective
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.topos.network import Network

SIZE = 16_000  # bytes of each rank's vector


def endpoints(flow: Flow, src: Host, dst: Host) -> tuple[RoCEPacketGenerator, RoCESink]:
    """One RoCE (network card transport) pair per message: line rate, one ACK at the end."""
    sender = RoCEPacketGenerator(src.env, flow, host=src, mtu=1000, rto=0)
    sink = RoCESink(dst.env, host=dst, size=cast(int, flow.size), ack_every_packets=1_000_000)
    return sender, sink


def step_of(messages: list[Message], m: Message) -> int:
    """A message's step is one more than the latest step among those it waits for."""
    return 1 + max((step_of(messages, messages[p]) for p in m.after), default=0)


def run_time(messages: list[Message], ranks: int) -> float:
    """Run a schedule over a star and return the completion time in seconds."""
    env = simpy.Environment()
    graph = nx.star_graph(["switch", *range(ranks)])
    nx.set_node_attributes(graph, "host", "type")
    graph.nodes["switch"]["type"] = "switch"
    net = Network(env, graph, rate=8e9, delay=500e-9)

    run = Collective(net, messages, range(ranks), roce=endpoints)
    env.run(until=run.done)
    return run.completion_time


def main() -> None:
    # The partners and ranges of one rank. The other ranks mirror them.
    print(f"4 ranks, {SIZE} bytes, the messages of rank 0:")
    small = halving_doubling_all_reduce(4, SIZE)
    for m in sorted((m for m in small if m.src == 0), key=lambda m: step_of(small, m)):
        print(f"  step {step_of(small, m)}: to rank {m.dst}, bytes {m.offset}..{m.offset + m.size}")

    print("\nranks   steps HD   HD (µs)   steps ring   ring (µs)")
    for ranks in (4, 8, 16):
        columns = [f"{ranks:5}"]
        for algorithm, width in ((halving_doubling_all_reduce, 8), (ring_all_reduce, 10)):
            messages = algorithm(ranks, SIZE)
            # Rank 0 sends once in every step, so count its messages.
            steps = sum(m.src == 0 for m in messages)
            columns.append(f"{steps:{width}} {run_time(messages, ranks) * 1e6:9.3f}")
        print("   ".join(columns))


if __name__ == "__main__":
    main()
