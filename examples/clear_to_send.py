"""What it costs to wait for the receiver's buffers: one large message with clear-to-send.

    rank 0 --> 10 us of wire --> switch --> 10 us of wire --> rank 1

Rank 0 sends 4 MB to rank 1 over links of 100 Gbit/s. NCCL, a library for collectives on GPUs, lets
data leave only after the receiver has sent a clear-to-send for a free buffer. Here a buffer holds
256 KiB, which takes 21 us to send. With a single buffer the link is idle for a round trip of 40 us
after each chunk. More buffers put more chunks on the way at a time. Each chunk is a flow of its own,
so the chunks on the way share the link and arrive close together. Then the clear-to-send messages
for the next ones leave close together too, and even with eight buffers the link has pauses.

The columns are the number of buffers and the time at which the last acknowledgment is back, first
if both ranks start together, then if rank 1 starts 200 us late. Without clear-to-send the sender
does not wait for the receiver at all.

Output:

    buffers   together   200 us late
          1   986.0 us     1186.0 us
          2   660.9 us      860.9 us
          4   498.8 us      698.8 us
          8   418.8 us      618.8 us
       none   360.7 us      360.7 us

    uv run python examples/clear_to_send.py
"""

import networkx as nx
import simpy

from ns.collectives import send_recv
from ns.collectives.rendezvous import Rendezvous, RendezvousCollective
from ns.collectives.runner import Collective
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.topos.network import Network


def roce(flow: Flow, src: Host, dst: Host) -> tuple[RoCEPacketGenerator, RoCESink]:
    """RoCE without congestion control sends at the rate of the link."""
    assert flow.size is not None
    sink = RoCESink(dst.env, host=dst, size=int(flow.size))
    sender = RoCEPacketGenerator(src.env, flow, host=src, sink=sink, mtu=4096, rto=1e-3)
    return sender, sink


def run(slots: int | None, late: float) -> float:
    """Return the completion time in microseconds. `slots=None` is without clear-to-send."""
    env = simpy.Environment()
    graph = nx.star_graph(["switch", "a", "b"])
    graph.add_node("switch", type="switch")
    graph.add_nodes_from("ab", type="host")
    net = Network(env, graph, rate=100e9, delay=10e-6)
    messages = send_recv(2, 4_000_000)

    if slots is None:
        done = Collective(net, messages, ["a", "b"], roce=roce)
    else:
        done = RendezvousCollective(
            net,
            messages,
            ["a", "b"],
            roce=roce,
            rendezvous=Rendezvous(slots=slots, chunk_bytes=256 * 1024),
            enter=[env.timeout(0), env.timeout(late)],
        )
    env.run(until=done.done)
    return done.completion_time * 1e6


def main() -> None:
    print("buffers   together   200 us late")
    for slots in (1, 2, 4, 8):
        print(f"{slots:7} {run(slots, 0):7.1f} us {run(slots, 200e-6):10.1f} us")
    print(f"   none {run(None, 0):7.1f} us {run(None, 200e-6):10.1f} us")


if __name__ == "__main__":
    main()
