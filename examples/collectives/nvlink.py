r"""NVLink: messages inside a server take a formula, not packets through the network.

    one server:                              two servers:

    GPU 0 --+                                GPU 0 (server 0) --+
            +-- NVLink switch                                   +-- network switch
    GPU 1 --+                                GPU 1 (server 1) --+
    80 Gbit/s, 25 ns per hop                 8 Gbit/s, 0.5 µs per link

NVLink is NVIDIA's fast link between the GPUs of one server. `Collective` looks at the `server`
attribute of each host. A message between two GPUs of one server is timed by `NVLink`; one between
servers is cut into packets and crosses the network. Both kinds can be in the same collective.

NVLink takes 2 x 25 ns (to the NVLink switch and on to the GPU), plus the bytes on the sender's port
at 80 Gbit/s (0.1 ns each), plus the last packet of up to 1,000 bytes again at the switch. So 100
bytes take 50 + 10 + 10 = 70 ns. Through the network, at 1 ns per byte, S bytes take S ns + the last
frame of up to 1,000 bytes again at the switch + 1,000 ns of links: 1.2 µs for 100 bytes.

In an all-to-all a GPU sends to all its neighbors at once over the same port. With 4 GPUs and three
12,000-byte messages per GPU, each one waits for 36,000 bytes to leave the port: 50 + 3,600 + 100 =
3.75 µs.

Output:

    one message, arrival time (µs)
       bytes    NVLink   network
         100     0.070     1.200
        1000     0.250     3.000
       48000     4.950    50.000

    all-to-all of 48,000 bytes on 4 GPUs of one server: 3.750 µs

    uv run python examples/collectives/nvlink.py
"""

from typing import cast

import networkx as nx
import simpy

from ns.collectives import Message, all_to_all, send_recv
from ns.collectives.nvlink import NVLink
from ns.collectives.runner import Collective
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.topos.network import Network


def endpoints(flow: Flow, src: Host, dst: Host) -> tuple[RoCEPacketGenerator, RoCESink]:
    """One RoCE (network card transport) pair per network message: one ACK at the end."""
    sender = RoCEPacketGenerator(src.env, flow, host=src, mtu=1000, rto=0)
    sink = RoCESink(dst.env, host=dst, size=cast(int, flow.size), ack_every_packets=1_000_000)
    return sender, sink


def arrival(messages: list[Message], servers: list[int]) -> float:
    """Run a schedule; return the time in seconds at which the last message has arrived."""
    env = simpy.Environment()

    # One switch for the network. GPU r is on server servers[r].
    graph = nx.star_graph(["switch", *range(len(servers))])
    nx.set_node_attributes(graph, "host", "type")
    graph.nodes["switch"]["type"] = "switch"
    for gpu, server in enumerate(servers):
        graph.nodes[gpu]["server"] = server
    net = Network(env, graph, rate=8e9, delay=500e-9)

    nvlink = NVLink(80e9, 25e-9)  # bits per second, seconds per hop
    run = Collective(net, messages, range(len(servers)), roce=endpoints, nvlink=nvlink)
    env.run(until=run.done)
    return max(cast(float, event.value) for event in run.received)


def main() -> None:
    print("one message, arrival time (µs)")
    print("   bytes    NVLink   network")
    for size in (100, 1_000, 48_000):
        # The same message between two GPUs of one server, and between two servers.
        same = arrival(send_recv(2, size), servers=[0, 0])
        other = arrival(send_recv(2, size), servers=[0, 1])
        print(f"{size:8} {same * 1e6:9.3f} {other * 1e6:9.3f}")

    time = arrival(all_to_all(4, size=48_000), servers=[0, 0, 0, 0])
    print(f"\nall-to-all of 48,000 bytes on 4 GPUs of one server: {time * 1e6:.3f} µs")


if __name__ == "__main__":
    main()
