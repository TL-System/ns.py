"""Falcon: after a loss, send only the lost packets again.

    0 --+
    1 --+
    ... +--- switch ----- 16
    15 -+

Sixteen hosts each send 256 kB to host 16 over links of 100 Gbit/s. The queue of the last link holds 64
packets, far fewer than the first windows of all senders together, so the first round trips lose many
packets. All rows use the windows of Swift, which follow the delay, and start with 16 packets.

* Swift over Go-back-N: the receiver throws away what comes after a lost packet, and the sender sends
  it all again.
* Falcon by distance: the receiver keeps what arrives and reports it in a bitmap. A packet is lost if
  another one arrived that is more than two numbers ahead of it.
* Falcon by time (RACK-TLP, the default): a packet is lost if one that left later has arrived, and a
  round trip and a quarter have passed. If the last packets of a flow are lost, a probe finds out.

"Replies" shows that Falcon answers several packets with one ACK while the window is large.

Output:

                     last flow  repeats  timeouts  replies
    Swift, Go-back-N    543 us      350        13     1024
    Falcon, distance    400 us      264        20      258
    Falcon, RACK-TLP    334 us      285         0      281

    uv run python examples/falcon.py
"""

import networkx as nx
import simpy

from ns.flow.falcon import Falcon
from ns.flow.flow import Flow
from ns.flow.swift import Swift
from ns.packet.falcon import FalconRoCE, FalconSink
from ns.packet.roce_sink import SwiftSink
from ns.packet.swift import SwiftRoCE
from ns.topos.network import Network

SENDERS = 16
SIZE = 256_000
RATE = 100e9
MTU = 4096
RTO = 250e-6


def simulate(name: str) -> None:
    env = simpy.Environment()
    graph = nx.star_graph(["switch", *range(SENDERS + 1)])
    for node in graph:
        graph.nodes[node]["type"] = "switch" if node == "switch" else "host"
    net = Network(env, graph, rate=RATE, delay=1e-6, waiting_limit=64)

    # A round trip without queues takes about 4.7 us.
    target = {"base_target_ns": 20_000, "hop_ns": 0}
    receiver = net.hosts[SENDERS]
    senders = []
    for src in range(SENDERS):
        net.route(src, [src, "switch", SENDERS])
        flow, host = Flow(src, src, SENDERS, size=SIZE), net.hosts[src]
        if name == "Swift, Go-back-N":
            swift_sink = SwiftSink(env, host=receiver, size=SIZE)
            swift = Swift(initial_cwnd=16, **target)
            sender = SwiftRoCE(env, flow, host=host, mtu=MTU, rto=RTO, cc=swift, sink=swift_sink)
        else:
            sink = FalconSink(env, host=receiver, size=SIZE)
            recovery = "distance" if name == "Falcon, distance" else "rack_tlp"
            cc = Falcon(initial_fcwnd=16, initial_ncwnd=16, recovery=recovery, **target)
            sender = FalconRoCE(env, flow, host=host, mtu=MTU, rto=RTO, cc=cc, sink=sink)
        senders.append(sender)

    env.run(until=env.all_of([sender.action for sender in senders]))
    repeats = sum(sender.retransmissions for sender in senders)
    timeouts = sum(sender.timeouts for sender in senders)
    print(
        f"{name:16} {env.now * 1e6:6.0f} us {repeats:8d} {timeouts:9d} {receiver.packets_sent:8d}"
    )


def main() -> None:
    print("                 last flow  repeats  timeouts  replies")
    for name in ("Swift, Go-back-N", "Falcon, distance", "Falcon, RACK-TLP"):
        simulate(name)


if __name__ == "__main__":
    main()
