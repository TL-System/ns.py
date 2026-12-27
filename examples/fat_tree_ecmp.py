r"""ECMP on a fat tree chooses twice on the way up, from two halves of one hash.

    core              0   1             2   3
                       \ /               \ /
    aggregation         4                 5          pod 0; pods 1 to 3 look alike
                        |  \           /  |
    edge                6 --\---------/-- 7          6 and 7 each link to 4 and 5
                       / \                / \
    host             20   21            22   23      pod 2 has hosts 28 to 31

Between two pods of this four-port fat tree there are four shortest paths, one
through each core switch. `routing.fat_tree_ecmp` picks one from a 64-bit hash:
the low 32 bits choose the aggregation switch at the edge switch, and the high 32
bits choose the core switch above it. Going down there is only one way.
`routing.fat_tree_flow_hash` makes the hash from what the flow carries (its hosts,
sizes and timing), not from its flow ID.

Hosts 20 to 23 each send 100 packets of 1000 bytes, one per microsecond, to hosts 28
to 31. Alone, a flow finishes at 105 µs: 99 µs, then six links of 1 µs each, all 8
Gbit/s. A link that two flows share gets two packets per microsecond and sends one.
With the flow hashes, flows 2 and 3 share the link from switch 7 to switch 5, which
needs 200 µs for their 200 packets. Flows 1 and 2 also share the link from switch 5
to core 3: flow 2 arrives there at half its rate, so about 50 of its packets get in
between the 100 of flow 1, which is done near 150 µs. The packets of flow 2 that
queued there then leave faster than they came, and on the way down they meet flow 3
again, on the link from switch 13 to edge switch 15. About 25 packets pile up on it,
so flows 2 and 3 end near 230 µs, not 205 µs.

Choosing the two halves of the hash by hand gives every flow a core of its own, and no
link carries two flows.

Output:
    Paths from host 20: to 21 has 1, to 22 has 2, to 28 has 4

    Hash from the flow
      flow 0: edge 6 -> aggregation 4 -> core 1, finished at 105 µs
      flow 1: edge 6 -> aggregation 5 -> core 3, finished at 155 µs
      flow 2: edge 7 -> aggregation 5 -> core 3, finished at 230 µs
      flow 3: edge 7 -> aggregation 5 -> core 2, finished at 229 µs
    Hash chosen by hand
      flow 0: edge 6 -> aggregation 4 -> core 0, finished at 105 µs
      flow 1: edge 6 -> aggregation 5 -> core 2, finished at 105 µs
      flow 2: edge 7 -> aggregation 4 -> core 1, finished at 105 µs
      flow 3: edge 7 -> aggregation 5 -> core 3, finished at 105 µs

    uv run python examples/fat_tree_ecmp.py
"""

import simpy

from ns.packet.constant import ConstantSource
from ns.packet.sink import PacketSink
from ns.topos import fattree
from ns.topos.network import Network
from ns.topos.routing import all_shortest_paths, fat_tree_ecmp, fat_tree_flow_hash


def run(by_hand: bool) -> None:
    env = simpy.Environment()
    graph = fattree.build(4)
    net = Network(env, graph, rate=8e9)  # bits/s, one byte per nanosecond

    paths, sinks = [], []
    for flow_id in range(4):
        src, dst = 20 + flow_id, 28 + flow_id

        if by_hand:
            # High half: which core. Low half: which aggregation switch.
            flow_hash = (flow_id // 2) << 32 | flow_id % 2
        else:
            # The hosts go in by their numbers in the network, not by node ID.
            flow_hash = fat_tree_flow_hash(
                net.hosts[src].origin.number,
                net.hosts[dst].origin.number,
                packet_size=1000,  # bytes
                size=100_000,  # bytes
                interval=1e-6,  # seconds
            )

        path = fat_tree_ecmp(all_shortest_paths(graph, src, dst), flow_hash)
        net.route(flow_id, path)
        paths.append(path)
        sink = net.hosts[dst].receivers[flow_id] = PacketSink(env)
        sinks.append(sink)
        ConstantSource(net.hosts[src], 1000, 1e-6, size=100_000, flow_id=flow_id)

    env.run()

    print("Hash chosen by hand" if by_hand else "Hash from the flow")
    for flow_id, (path, sink) in enumerate(zip(paths, sinks)):
        # A path between pods: host, edge, aggregation, core, aggregation, edge, host.
        edge, aggregation, core = path[1:4]
        finished = sink.last_arrival[flow_id] * 1e6
        print(
            f"  flow {flow_id}: edge {edge} -> aggregation {aggregation} -> core {core}, "
            f"finished at {finished:.0f} µs"
        )


def main() -> None:
    graph = fattree.build(4)
    # The closer the two hosts, the fewer the choices.
    near, pod, far = (len(all_shortest_paths(graph, 20, dst)) for dst in (21, 22, 28))
    print(f"Paths from host 20: to 21 has {near}, to 22 has {pod}, to 28 has {far}\n")

    run(by_hand=False)
    run(by_hand=True)


if __name__ == "__main__":
    main()
