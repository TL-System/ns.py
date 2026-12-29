"""PLB: two flows that share a congested path notice it, and one of them moves to an idle path.

    host a --+             +--> aggregation 1 --> 2 cores --+
             +--> edge ----+                                +--> hosts c and d in another pod
    host b --+             +--> aggregation 2 --> 2 cores --+

In this fat tree (k=4) every link carries 8 Gbit/s, and each switch hashes the flow and its flow
label to choose among equal links. Here both flows get the same uplink, although the other one is
idle, so each has about half of its speed.

The senders use Swift, which keeps the queue near a target delay but cannot leave the path. With
PLB a sender counts the round trips in which at least half of the packets came back late. After
three in a row (the default is five) it takes a new label, a number drawn at random, and its next
packets may take another path. It took four labels in all until each flow had an uplink of its own.
Flow 1 sends a few packets again: those on the new path overtook some on the old one, and Go-back-N
takes that for a loss.

Output:

    without PLB
      flow 0: 1.83 ms, moves: 0, repeats: 0
      flow 1: 2.03 ms, moves: 0, repeats: 0
    with PLB
      flow 0: 1.20 ms, moves: 1, repeats: 0
      flow 1: 1.27 ms, moves: 3, repeats: 7

    uv run python examples/plb.py
"""

import simpy

from ns.flow.flow import Flow
from ns.flow.plb import PLB
from ns.flow.swift import Swift
from ns.packet.roce_sink import SwiftSink
from ns.packet.swift import SwiftRoCE
from ns.topos import fattree
from ns.topos.network import Network
from ns.topos.routing import all_shortest_paths

SIZE = 1_000_000  # bytes


def simulate(balance: bool) -> None:
    env = simpy.Environment()
    graph = fattree.build(4)
    net = Network(env, graph, rate=8e9, delay=500e-9)

    # The first two hosts share an edge switch. The last ones are in another pod.
    hosts = sorted(v for v in graph if graph.nodes[v]["type"] == "host")
    pairs = [(hosts[0], hosts[-1]), (hosts[1], hosts[-3])]

    senders = []
    for flow_id, (src, dst) in enumerate(pairs):
        # Every switch hashes the label. This seed puts both flows on one uplink.
        net.route_by_label(flow_id, all_shortest_paths(graph, src, dst), seed=4)

        flow = Flow(flow_id, src, dst, size=SIZE)
        sink = SwiftSink(env, host=net.hosts[dst], size=SIZE, rx_service_rate=8e9)

        # An idle path takes about 12.5 us there and back.
        cc = Swift(base_target_ns=15_000, hop_ns=0, initial_cwnd=8, ema_alpha=0.5)
        plb = PLB(attempt_threshold=3) if balance else None
        sender = SwiftRoCE(
            env, flow, host=net.hosts[src], mtu=1000, rto=200e-6, cc=cc, sink=sink, plb=plb
        )
        senders.append(sender)

    print("with PLB" if balance else "without PLB")
    for sender in senders:
        env.run(until=sender.action)
        moves = sender.plb.moves if sender.plb else 0
        print(
            f"  flow {sender.flow.fid}: {env.now * 1e3:.2f} ms, moves: {moves}, "
            f"repeats: {sender.retransmissions}"
        )


def main() -> None:
    simulate(balance=False)
    simulate(balance=True)


if __name__ == "__main__":
    main()
