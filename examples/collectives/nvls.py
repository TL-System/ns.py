r"""NVLS AllReduce: the switch inside a server does the adding, so each GPU sends the vector once.

    GPU 0 (head)   GPU 1   GPU 2   GPU 3        one server: NVLink at 80 Gbit/s,
         \           |       |      /           25 ns from a GPU to the switch
          ---------- NVSwitch ------

In an AllReduce every GPU has a vector, and all end up with the sum. NVLS is NVLink SHARP: the
NVLink switch adds up the data that passes through it. In the schedule one GPU, the "head", stands
for the switch. The other GPUs send it their whole vector, it adds them up, and it sends the sum to
each of them. A ring AllReduce on 4 GPUs would have every GPU send 1.5 vectors. Here a GPU that is
not the head sends one vector and receives one.

At 80 Gbit/s a byte takes 0.1 ns. NVLink times a message as 2 x 25 ns + its bytes + the last
1,000-byte packet at the switch, so the 48,000-byte vector needs 50 + 4,800 + 100 = 4.95 µs. The
head then spends `reduce` (here 1 µs) plus the time to put the result on its port once (4.8 µs),
and the sum goes down in 4.95 µs more: 4.95 + 5.8 + 4.95 = 15.7 µs.

With four heads, the vector is cut into four stripes of 12,000 bytes, one per head, that are handled
at the same time, so each message is shorter: 1.35 + (1.2 + 1) + 1.35 = 4.9 µs. NVLink times every
message here on its own, so the stripes of one GPU do not slow each other down: read that row as a
best case.

For comparison, a ring AllReduce on the same server takes 8.1 µs, less than NVLS with one head. That
is due to a simplification: the head waits for the whole stripe before it adds and sends, while a
real switch adds packet by packet as the data passes through it.

Output:

    one head, messages and arrival times (µs):
      1->0 up    4.950    2->0 up    4.950    3->0 up    4.950
      0->1 down 15.700    0->2 down 15.700    0->3 down 15.700

    heads            completion (µs)
    GPU 0                     15.700
    GPUs 0, 1, 2, 3            4.900

    uv run python examples/collectives/nvls.py
"""

from typing import cast

import networkx as nx
import simpy

from ns.collectives import Message, nvls_all_reduce
from ns.collectives.nvlink import NVLink
from ns.collectives.runner import Collective
from ns.topos.network import Network

SIZE = 48_000  # bytes


def run(messages: list[Message]) -> Collective:
    """Time a schedule inside one server of four GPUs."""
    env = simpy.Environment()

    # NVLink uses the `server` attribute to tell that all GPUs are neighbors. The graph's own
    # links are never used here, but every host still needs one.
    graph = nx.star_graph(["switch", 0, 1, 2, 3])
    nx.set_node_attributes(graph, "host", "type")
    nx.set_node_attributes(graph, 0, "server")
    graph.nodes["switch"]["type"] = "switch"
    net = Network(env, graph, rate=8e9, delay=500e-9)

    collective = Collective(net, messages, range(4), nvlink=NVLink(80e9, 25e-9))
    env.run(until=collective.done)
    return collective


def main() -> None:
    # Pass the schedule object itself to Collective: it carries the reduction time.
    one_head = nvls_all_reduce(4, SIZE, head=0, reduce=1e-6)
    result = run(one_head)

    print("one head, messages and arrival times (µs):")
    for up, label in ((True, "up  "), (False, "down")):
        arrivals = [
            f"{m.src}->{m.dst} {label} {cast(float, result.received[m.id].value) * 1e6:6.3f}"
            for m in one_head
            if m.reduce == up
        ]
        print("  " + "    ".join(arrivals))

    # Four heads take turns, each with a stripe of a quarter of the vector.
    four_heads = nvls_all_reduce(4, SIZE, heads=[0, 1, 2, 3], chunk_bytes=SIZE // 4, reduce=1e-6)
    print("\nheads            completion (µs)")
    for name, messages in (("GPU 0", one_head), ("GPUs 0, 1, 2, 3", four_heads)):
        print(f"{name:15} {run(messages).completion_time * 1e6:16.3f}")


if __name__ == "__main__":
    main()
