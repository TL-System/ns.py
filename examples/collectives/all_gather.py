r"""Ring AllGather: every rank starts with one block and ends with all four.

    ring order:  0 -> 1 -> 2 -> 3 -> 0        all four on one switch, 8 Gbit/s, 0.5 µs per link

A "rank" is one of the hosts that take part. Each rank sends its own block to the next rank, and
then keeps passing on the block that it has just received. After ranks - 1 = 3 steps every block has
visited every rank. Nothing is added up: blocks are only copied. A ring AllReduce, which leaves the
sum of all vectors on every rank, is a ReduceScatter followed by exactly this AllGather.

Each block is 12,000 bytes. At 8 Gbit/s a byte takes 1 ns, so a step is 12 µs to send + 1 µs for the
last frame at the switch + 1 µs of links + 1.128 µs for the ACK = 15.128 µs. The AllGather needs 3
steps (45.384 µs) and each rank sends 36,000 bytes. The AllReduce of the same 48,000-byte vector
needs 6 steps and twice the bytes.

Why 3.128 µs: the switch forwards a frame only when it has all of it, so the last 1,000-byte frame
is sent twice (1 µs). The two links take 1 µs. The ACK (acknowledgment) has 64 bytes, is sent twice
too, and has two links to cross (1.128 µs). `send_recv.py` shows this for a single message.

For comparison, the output also shows the obvious other way: every rank sends its block straight to
each of the other three at once. Those three copies share the rank's link, so 36 µs of sending are
needed there too, but the fixed 3.128 µs are paid once and not three times: 39.128 µs. The ring's
merit is that a rank talks to one neighbor only, not that it is faster on a switch.

Output:

    block held by each rank after each step (start: rank r has block r)
    step 1:  rank 0: AD    rank 1: AB    rank 2: BC    rank 3: CD
    step 2:  rank 0: ACD   rank 1: ABD   rank 2: ABC   rank 3: BCD
    step 3:  rank 0: ABCD  rank 1: ABCD  rank 2: ABCD  rank 3: ABCD

    collective           bytes sent per rank   completion (µs)
    ring AllGather                     36000            45.384
    direct exchange                    36000            39.128
    ring AllReduce                     72000            90.768

    uv run python examples/collectives/all_gather.py
"""

from itertools import groupby
from typing import cast

import networkx as nx
import simpy

from ns.collectives import Message, all_to_all, ring_all_gather, ring_all_reduce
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


def run_time(messages: list[Message]) -> float:
    """Run a schedule over a four-host star and return the completion time in seconds."""
    env = simpy.Environment()
    graph = nx.star_graph(["switch", 0, 1, 2, 3])
    nx.set_node_attributes(graph, "host", "type")
    graph.nodes["switch"]["type"] = "switch"
    net = Network(env, graph, rate=8e9, delay=500e-9)

    run = Collective(net, messages, range(4), roce=endpoints)
    env.run(until=run.done)
    return run.completion_time


def main() -> None:
    gather = ring_all_gather(4, size=4 * BLOCK)

    # Follow the blocks step by step. Block r is the one rank r starts with.
    print("block held by each rank after each step (start: rank r has block r)")
    held = [{"ABCD"[rank]} for rank in range(4)]
    ordered = sorted(gather, key=lambda m: step_of(gather, m))
    for step, group in groupby(ordered, key=lambda m: step_of(gather, m)):
        for m in group:
            held[m.dst].add("ABCD"[m.offset // BLOCK])
        cells = [f"rank {r}: {''.join(sorted(blocks)):4}" for r, blocks in enumerate(held)]
        print(f"step {step}:  " + "  ".join(cells).rstrip())

    # "Direct exchange" is an all-to-all in which each rank's four blocks are its own block.
    schedules = {
        "ring AllGather": gather,
        "direct exchange": all_to_all(4, size=4 * BLOCK),
        "ring AllReduce": ring_all_reduce(4, size=4 * BLOCK),
    }
    print("\ncollective           bytes sent per rank   completion (µs)")
    for name, messages in schedules.items():
        sent = sum(m.size for m in messages if m.src == 0)
        print(f"{name:20} {sent:19} {run_time(messages) * 1e6:17.3f}")


if __name__ == "__main__":
    main()
