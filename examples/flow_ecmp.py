r"""ECMP gives each flow one path by a hash, so two flows can collide on it.

    spine            0        1        2        3
                     |        |        |        |      every leaf links to every spine
                  ---+--------+--------+--------+---
                         |                 |
    leaf                 4                 5
                      / |  | \          / |  | \
    host             6  7  8  9       10 11 12 13      every link: 8 Gbit/s

ECMP (equal-cost multipath) picks one of the equally short paths for each flow.
`routing.ecmp` hashes the seed, the two hosts and the flow ID, so all packets of
a flow follow each other. A hash knows nothing about the load: two flows may get
the same spine while another spine stays idle. A different seed deals the flows
again, and whether it deals them better is luck.

Hosts 6 to 9 each send 100 packets of 1000 bytes, one per microsecond, to hosts
10 to 13. A flow that has its spine to itself delivers the last packet at 103 µs:
99 µs to start the last packet, then four links of 1 µs. Two flows on one spine
offer 16 Gbit/s to an 8 Gbit/s link. The link needs 200 µs for their 200 packets,
so they finish at 202 and 203 µs.

Output:
    Seed 0
      flow 0: spine 0, finished at 103 µs
      flow 1: spine 1, finished at 202 µs
      flow 2: spine 3, finished at 103 µs
      flow 3: spine 1, finished at 203 µs
    Seed 4
      flow 0: spine 3, finished at 103 µs
      flow 1: spine 2, finished at 103 µs
      flow 2: spine 1, finished at 103 µs
      flow 3: spine 0, finished at 103 µs

    uv run python examples/flow_ecmp.py
"""

import simpy

from ns.packet.constant import ConstantSource
from ns.packet.sink import PacketSink
from ns.topos import leaf_spine
from ns.topos.network import Network
from ns.topos.routing import all_shortest_paths, ecmp


def run(seed: int) -> None:
    env = simpy.Environment()
    graph = leaf_spine.build(leaves=2, spines=4, hosts_per_leaf=4)
    net = Network(env, graph, rate=8e9)  # bits/s, one byte per nanosecond

    spines, sinks = [], []
    for flow_id in range(4):
        src, dst = 6 + flow_id, 10 + flow_id

        # One path per spine. The hash picks one, once, for the whole flow.
        path = ecmp(all_shortest_paths(graph, src, dst), flow_id, seed)
        net.route(flow_id, path)
        spines.append(path[2])  # the path is host, leaf, spine, leaf, host

        sink = net.hosts[dst].receivers[flow_id] = PacketSink(env)
        sinks.append(sink)

        # 100,000 bytes at one 1000-byte packet per microsecond.
        ConstantSource(
            net.hosts[src], packet_size=1000, interval=1e-6, size=100_000, flow_id=flow_id
        )

    env.run()

    print(f"Seed {seed}")
    for flow_id, (spine, sink) in enumerate(zip(spines, sinks)):
        finished = sink.last_arrival[flow_id] * 1e6
        print(f"  flow {flow_id}: spine {spine}, finished at {finished:.0f} µs")


def main() -> None:
    # The same four flows, dealt to the spines in two ways.
    run(seed=0)
    run(seed=4)


if __name__ == "__main__":
    main()
