r"""All-to-all: every rank sends a different block to every other rank, all at once.

    one switch:                     two switches, one link between them:

      0   1   2   3                   0 --+                +-- 2
       \  |   |  /                        +-- left ---- right
          switch                      1 --+                +-- 3

A "rank" is one of the hosts that take part. No message depends on another, so all 12 (4 ranks x 3
peers) start at time zero. Each carries one quarter of the sender's 48,000-byte vector (12,000
bytes); the sender keeps its own block. All links run at 8 Gbit/s (1 ns per byte) with 0.5 µs of
propagation.

On one switch every host link carries 3 blocks in each direction: 36 µs of sending, plus 3.128 µs
for the switch, the links and the ACK, 39.128 µs. Between two switches, ranks 0 and 1 each send two
blocks to the other side, so 4 blocks, 48 µs of sending, must cross the one middle link: the
all-to-all is now limited by that link and not by the hosts. A ring AllReduce (the sum of all
vectors, for every rank) of the same vector sends only one block at a time across the middle link in
each direction, so the link is never a bottleneck for it: it only pays for one more switch and link
in each of its 6 steps (about 2 µs).

Why 3.128 µs: the switch forwards a frame only when it has all of it, so the last 1,000-byte frame
is sent twice (1 µs). The two links take 1 µs. The ACK (acknowledgment) has 64 bytes, is sent twice
too, and has two links to cross (1.128 µs). `send_recv.py` shows this for a single message.

Output:

    messages of rank 0: 0->1, 0->2, 0->3 (12000 bytes each, at time zero)

    network         collective      bytes left->right   completion (µs)
    one switch      all-to-all                      -            39.128
    two switches    all-to-all                  48000            53.192
    one switch      ring AllReduce                  -            90.768
    two switches    ring AllReduce              72000           103.472

    uv run python examples/collectives/all_to_all.py
"""

from typing import cast

import networkx as nx
import simpy

from ns.collectives import Message, all_to_all, ring_all_reduce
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


def run_time(messages: list[Message], two_switches: bool) -> float:
    """Run a schedule with one or two switches and return the completion time in seconds."""
    env = simpy.Environment()

    # Hosts 0 and 1 hang on the left switch, 2 and 3 on the right one, or all on one switch.
    right = "right" if two_switches else "left"
    graph = nx.Graph([(0, "left"), (1, "left"), (2, right), (3, right)])
    if two_switches:
        graph.add_edge("left", "right")
    for node in graph:
        graph.nodes[node]["type"] = "host" if isinstance(node, int) else "switch"

    net = Network(env, graph, rate=8e9, delay=500e-9)
    run = Collective(net, messages, range(4), roce=endpoints)
    env.run(until=run.done)
    return run.completion_time


def main() -> None:
    exchange = all_to_all(4, size=48_000)
    mine = [f"{m.src}->{m.dst}" for m in exchange if m.src == 0]
    print(f"messages of rank 0: {', '.join(mine)} ({exchange[0].size} bytes each, at time zero)")

    print("\nnetwork         collective      bytes left->right   completion (µs)")
    for name, messages in (
        ("all-to-all", exchange),
        ("ring AllReduce", ring_all_reduce(4, 48_000)),
    ):
        for two_switches in (False, True):
            # A message crosses the middle link if it goes from ranks 0, 1 to 2, 3.
            crossing = sum(m.size for m in messages if m.src < 2 <= m.dst)
            network = "two switches" if two_switches else "one switch"
            bytes_across = str(crossing) if two_switches else "-"
            time = run_time(messages, two_switches)
            print(f"{network:15} {name:15} {bytes_across:>17} {time * 1e6:17.3f}")


if __name__ == "__main__":
    main()
