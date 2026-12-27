r"""One message from rank 0 to rank 1: the building block of every collective.

    rank 0 (host a) --- switch --- rank 1 (host b)      8 Gbit/s, 0.5 µs per link

A collective is a data exchange of a group of hosts, and each member is a "rank". The smallest one,
send and receive, is a single message. It has two ends. The receiver "has" it when the last byte has
arrived, and the sender is done when the receiver's ACK (acknowledgment) is back. A schedule makes a
later message wait for one of these two, depending on which of the two ranks sends it.

At 8 Gbit/s a byte takes 1 ns. The message is sent in frames of 1,000 bytes, and the switch forwards
a frame once it has all of it. So S bytes arrive after S ns (rank 0 sends) + 1,000 ns (the switch
sends the last frame) + 2 x 500 ns (two links) = S + 2,000 ns. The ACK of 64 bytes needs 2 x 64 + 2
x 500 = 1,128 ns for the way back. At 1,000 bytes the fixed 2 µs are two thirds of the time until
the message is there, at 1,000,000 bytes only 0.2%. The last column, the goodput, is the message in
bits divided by that time.

Output:

       bytes   received (µs)   acked (µs)   goodput (Gbit/s)
        1000           3.000        4.128               2.67
       10000          12.000       13.128               6.67
      100000         102.000      103.128               7.84
     1000000        1002.000     1003.128               7.98

    uv run python examples/collectives/send_recv.py
"""

from typing import cast

import networkx as nx
import simpy

from ns.collectives import send_recv
from ns.collectives.runner import Collective
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.topos.network import Network


def endpoints(flow: Flow, src: Host, dst: Host) -> tuple[RoCEPacketGenerator, RoCESink]:
    """One RoCE (network card transport) pair per message: line rate, one ACK at the end."""
    sender = RoCEPacketGenerator(src.env, flow, host=src, mtu=1000, rto=0)

    # An ACK for every frame would only add traffic here: nothing is ever lost.
    sink = RoCESink(dst.env, host=dst, size=cast(int, flow.size), ack_every_packets=1_000_000)
    return sender, sink


def main() -> None:
    print("   bytes   received (µs)   acked (µs)   goodput (Gbit/s)")
    for size in (1_000, 10_000, 100_000, 1_000_000):
        env = simpy.Environment()

        # Two hosts and the switch between them.
        graph = nx.path_graph(["a", "switch", "b"])
        nx.set_node_attributes(graph, {"a": "host", "switch": "switch", "b": "host"}, "type")
        net = Network(env, graph, rate=8e9, delay=500e-9)

        # The schedule has one message, 0 -> 1. Rank 0 runs on a and rank 1 on b.
        run = Collective(net, send_recv(2, size), ["a", "b"], roce=endpoints)
        env.run(until=run.done)

        # Both ends of message 0 have an event, whose value is the time it fired.
        received = cast(float, run.received[0].value)
        acked = cast(float, run.acked[0].value)

        # Bytes to bits, over the time until the receiver has everything.
        goodput = 8 * size / received / 1e9
        print(f"{size:8} {received * 1e6:15.3f} {acked * 1e6:12.3f} {goodput:18.2f}")


if __name__ == "__main__":
    main()
