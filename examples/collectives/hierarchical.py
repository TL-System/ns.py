r"""Hierarchical AllReduce: add up inside each server first, so less crosses between servers.

    server 0: GPUs 0, 1 -- switch s0 ====== switch s1 -- GPUs 2, 3 :server 1
              (32 Gbit/s to the switch)    (8 Gbit/s between the servers, the slow part)

In an AllReduce every GPU has a vector, and all end up with the sum. The GPUs of a server have fast
links among themselves, the servers a slower network. The algorithm has three phases, all of them
rings. (1) Inside each server the GPUs add up, so each GPU holds its server's sum of one half of the
vector. (2) GPUs with the same position in their server form a ring across the servers and finish
that half. (3) The GPUs of a server pass the halves to each other. Ranks 0 and 1 are on server 0,
ranks 2 and 3 on server 1.

With 2 servers of 2 GPUs and S = 48,000 bytes, each GPU position (0 and 1) sends 2 messages of S/4
across in each direction in phase 2, so together they put S = 48,000 bytes on the slow link each
way. A ring over all four ranks (0 -> 1 -> 2 -> 3 -> 0) crosses once in each direction (1->2 and
3->0) in each of its 6 steps: 6 x S/4 = 72,000 bytes each way. The slow link needs 1 ns per byte, so
it is busy for 48 µs against 72 µs, 24 µs less. Two smaller effects nearly cancel: phases 1 and 3
add 2 x 6 µs of sending inside the servers, and 4 steps instead of 6 save about 11.5 µs of fixed
costs (links, switches, ACKs). So the gap between the two completion times is 23.5 µs.

Output:

    phase 1 (inside servers): 0->1 1->0 2->3 3->2
    phase 2 (between servers): 0->2 1->3 2->0 3->1 0->2 1->3 2->0 3->1
    phase 3 (inside servers): 0->1 1->0 2->3 3->2

    algorithm      bytes server 0 -> 1   completion (µs)
    hierarchical                 48000            71.022
    ring                         72000            94.506

    uv run python examples/collectives/hierarchical.py
"""

from typing import cast

import networkx as nx
import simpy

from ns.collectives import Message, hierarchical_all_reduce, ring_all_reduce
from ns.collectives.runner import Collective
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.topos.network import Network

SIZE = 48_000  # bytes


def endpoints(flow: Flow, src: Host, dst: Host) -> tuple[RoCEPacketGenerator, RoCESink]:
    """One RoCE (network card transport) pair per message: line rate, one ACK at the end."""
    sender = RoCEPacketGenerator(src.env, flow, host=src, mtu=1000, rto=0)
    sink = RoCESink(dst.env, host=dst, size=cast(int, flow.size), ack_every_packets=1_000_000)
    return sender, sink


def step_of(messages: list[Message], m: Message) -> int:
    """A message's step is one more than the latest step among those it waits for."""
    return 1 + max((step_of(messages, messages[p]) for p in m.after), default=0)


def run_time(messages: list[Message]) -> float:
    """Run a schedule over two servers joined by a slow link; return the time in seconds."""
    env = simpy.Environment()

    # Each server has a switch, its GPUs hang on it, and the two switches are joined.
    graph = nx.Graph([(0, "s0"), (1, "s0"), (2, "s1"), (3, "s1")])
    graph.add_edge("s0", "s1", rate=8e9)  # bits per second, overrides the fast default
    for node in graph:
        graph.nodes[node]["type"] = "host" if isinstance(node, int) else "switch"
    net = Network(env, graph, rate=32e9, delay=500e-9)

    run = Collective(net, messages, range(4), roce=endpoints)
    env.run(until=run.done)
    return run.completion_time


def main() -> None:
    messages = hierarchical_all_reduce(4, SIZE, gpus_per_server=2)

    # Phase 1 is step 1 (one hop around a ring of two), phase 2 is steps 2 and 3, phase 3 is 4.
    ordered = sorted(messages, key=lambda m: (step_of(messages, m), m.src))
    phases = {"1 (inside servers)": [1], "2 (between servers)": [2, 3], "3 (inside servers)": [4]}
    for phase, steps in phases.items():
        sends = [f"{m.src}->{m.dst}" for m in ordered if step_of(messages, m) in steps]
        print(f"phase {phase}: " + " ".join(sends))

    print("\nalgorithm      bytes server 0 -> 1   completion (µs)")
    for name, schedule in (("hierarchical", messages), ("ring", ring_all_reduce(4, SIZE))):
        crossing = sum(m.size for m in schedule if m.src < 2 <= m.dst)
        print(f"{name:14} {crossing:19} {run_time(schedule) * 1e6:17.3f}")


if __name__ == "__main__":
    main()
