r"""All-to-all for a mixture of experts: popular experts make the traffic uneven.

    0   1   2   3       four ranks, each with 2 experts (small networks), on one switch
     \  |   |  /        8 Gbit/s (1 ns per byte), 0.5 µs per link
        switch

A "rank" is one of the hosts that take part. Each rank has 16 "tokens" (pieces of input) of 3,000
bytes per copy, and each token goes to 2 of the 8 experts. The "dispatch" all-to-all carries the
copies to the ranks that host the chosen experts, and the "combine" all-to-all (the transposed
matrix) brings the results back. With "uniform" choices every expert is equally likely. With Zipf
("zipf1") the second most popular expert is half as likely as the first, the third a third, and so
on. Copies for a rank's own experts stay local.

Each rank routes 96,000 bytes (16 tokens x 2 experts x 3,000). The time is set by the busiest link:
the largest number of bytes that one rank sends (a row) or receives (a column). At 8 Gbit/s these
bytes take that many ns, and the switch, the links and the ACKs (acknowledgments) add 3.32 µs.

The output shows the bytes from each source (row) to each rank (column), then the busiest link and
the completion time. With Zipf choices rank 1 hosts the popular experts: it receives far more than
the others in the dispatch, and sends far more in the combine. The seed was picked to show this
clearly. Over 1000 seeds the busiest link carries 86,000 bytes on average with uniform choices and
119,000 with Zipf.

Output:

    uniform, dispatch: bytes from rank (row) to rank (column)
                 0      1      2      3
          0      -  21000  27000  24000
          1  27000      -  27000  15000
          2  18000  21000      -  27000
          3  18000  27000  15000      -
    busiest link: 72000 bytes, completion: 75.320 µs

    zipf1, dispatch: bytes from rank (row) to rank (column)
                 0      1      2      3
          0      -  51000  12000   3000
          1  15000      -   6000  15000
          2  30000  48000      -  12000
          3   9000  66000   9000      -
    busiest link: 165000 bytes, completion: 168.320 µs

    zipf1, combine: bytes from rank (row) to rank (column)
                 0      1      2      3
          0      -  15000  30000   9000
          1  51000      -  48000  66000
          2  12000   6000      -   9000
          3   3000  15000  12000      -
    busiest link: 165000 bytes, completion: 168.320 µs

    uv run python examples/collectives/expert_all_to_all.py
"""

from typing import cast

import networkx as nx
import simpy

from ns.collectives import expert_all_to_all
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


def show(skew: str, transpose: bool) -> None:
    """Print one routing matrix and time it on a four-host star."""

    # The same seed gives the same choices, so combine is the mirror image of dispatch.
    messages = expert_all_to_all(4, size=96_000, seed=29, skew=skew, transpose=transpose)
    matrix = [[0] * 4 for _ in range(4)]
    for m in messages:
        matrix[m.src][m.dst] = m.size

    print(
        f"{skew}, {'combine' if transpose else 'dispatch'}: bytes from rank (row) to rank (column)"
    )
    print("             0      1      2      3")
    for src, row in enumerate(matrix):
        cells = [f"{'-' if dst == src else size:>7}" for dst, size in enumerate(row)]
        print(f"      {src}" + "".join(cells))

    env = simpy.Environment()
    graph = nx.star_graph(["switch", 0, 1, 2, 3])
    nx.set_node_attributes(graph, "host", "type")
    graph.nodes["switch"]["type"] = "switch"
    net = Network(env, graph, rate=8e9, delay=500e-9)
    run = Collective(net, messages, range(4), roce=endpoints)
    env.run(until=run.done)

    # zip(*matrix) turns columns into rows, so this is the largest row or column sum.
    busiest = max(sum(line) for line in [*matrix, *zip(*matrix)])
    print(f"busiest link: {busiest} bytes, completion: {run.completion_time * 1e6:.3f} µs")


def main() -> None:
    show("uniform", transpose=False)
    print()
    show("zipf1", transpose=False)
    print()
    show("zipf1", transpose=True)


if __name__ == "__main__":
    main()
