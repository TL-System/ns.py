"""Spraying picks a path for every packet: compare the four modes of `Network.spray`.

                +--- spine 0 ---+
                +--- spine 1 ---+   <- the link from spine 1 to leaf 5 runs at 1 Gbit/s
    6 --- leaf 4               leaf 5 --- 7
                +--- spine 2 ---+      all other links run at 8 Gbit/s
                +--- spine 3 ---+

Ordinary ECMP gives a flow one path, spraying chooses again for each packet.
"random" draws a path for every packet, and "permute" uses every path once per
round of four. "ecmp" writes a small number, the entropy value, into each packet
and lets the switches hash it, so it goes round the values, not the paths: two
values can lead to the same spine. "feedback" does the same, but the sender
leaves out a value for a while after a congestion mark came back for it.
Paths differ in delay, so packets arrive out of order. The `DCQCNSource` used here
sends at a fixed rate and resends nothing, so nothing else reacts to the order.

Host 6 sends 100 packets of 1000 bytes to host 7, one per microsecond: its DCQCN
rate is pinned at 8 Gbit/s, so only the choice of paths differs. A packet takes 1 µs
on a fast link and 8 µs on the slow one. The slow output marks every packet that it
sends, and the receiver answers each mark with a congestion notification (CNP). The
last arrival is set by the slow link: about 8 µs for every packet sent through it,
so 100 packets need 800 µs and a quarter of them 200 µs.

"One path" is a flow without spraying that got the slow spine, the worst case: on any
other spine it would be done at 103 µs. Spraying avoids that bad luck, but then every
flow sends some packets over the slow link.

Here "ecmp" does worse than "permute" because 6 of its 16 values lead to spine 1,
not the 4 of an even share. "feedback" learns to avoid them from the CNPs. "Late"
counts the packets that arrive after a packet that was sent after them.

Output:
    Mode       Packets on spine 0, 1, 2, 3     Late   Last arrival (µs)
    one path     0 100   0   0                    0                 803
    random      21  34  17  28                   34                 275
    permute     25  25  25  25                   25                 203
    ecmp        25  37  19  19                   37                 300
    feedback    33  14  26  27                   14                 116

    uv run python examples/spraying.py
"""

import simpy

from ns.flow.dcqcn import DCQCN
from ns.flow.flow import Flow
from ns.packet.dcqcn_source import DCQCNSink, DCQCNSource
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer
from ns.topos import leaf_spine
from ns.topos.network import Network
from ns.topos.routing import all_shortest_paths


def run(mode: str) -> None:
    env = simpy.Environment()
    graph = leaf_spine.build(leaves=2, spines=4)
    graph[1][5]["rate"] = 1e9  # bits/s: a degraded link from spine 1 to leaf 5

    # ECN marking: a step, so a queue marks every packet that brings the waiting bytes,
    # its own included, to `kmin` or more. Only the slow output gets a low threshold:
    # one packet, so it marks all that it gets.
    never = ECNRamp(kmin=64_000, kmax=64_000, pmax=1, capacity=200_000)  # bytes
    net = Network(env, graph, rate=8e9, ecn=never)
    slow = net.ports[1, 5]
    assert isinstance(slow, FIFOServer)  # what a FIFO switch with `ecn` sends with
    slow.ecn = ECNRamp(kmin=1000, kmax=1000, pmax=1, capacity=200_000)

    paths = all_shortest_paths(graph, 6, 7)
    if mode == "one path":
        net.route(0, paths[1])  # the path through the slow link
    elif mode == "ecmp":
        net.spray(0, paths, mode=mode, entropy_count=16)
    elif mode == "feedback":
        # Leave a marked value out for 100 µs, unless all of them are marked.
        net.spray(0, paths, mode=mode, entropy_count=16, hold=100e-6, saturated_pct=100)
    else:
        net.spray(0, paths, mode=mode)

    # A minimum rate equal to the maximum keeps the CNPs from slowing the sender.
    control = DCQCN(8e9, min_rate=8_000_000_000)
    sink = DCQCNSink(env, host=net.hosts[7])
    flow = Flow(0, 6, 7, size=100_000)
    DCQCNSource(env, flow, control, host=net.hosts[6], mtu=1000, sink=sink)
    env.run()

    # Count on the links from leaf 4 up to each spine.
    load = "".join(f"{net.wires[4, spine].packets_rec:4}" for spine in range(4))

    # `packet_times` holds, in arrival order, when each packet was sent.
    late, newest = 0, 0.0
    for sent in sink.packet_times[0]:
        late += sent < newest
        newest = max(newest, sent)

    print(f"{mode:<10}{load:<30}{late:>7}{sink.last_arrival[0] * 1e6:>20.0f}")


def main() -> None:
    print("Mode       Packets on spine 0, 1, 2, 3     Late   Last arrival (µs)")
    for mode in ("one path", "random", "permute", "ecmp", "feedback"):
        run(mode)


if __name__ == "__main__":
    main()
