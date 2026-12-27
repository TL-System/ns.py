r"""Rail ECMP: no choice on one rail, a hashed spine for every message across rails.

    spine (PSW)       14      15      16      17       every switch links to all of these
                        \      |       |      /
    rail switch (ASW)        12                13
                        rail 0: GPUs       rail 1: GPUs
                        0, 2, 4, 6         1, 3, 5, 7

Server 0 holds GPUs 0 and 1, server 1 holds GPUs 2 and 3, and so on. GPUs at the
same place in their servers form a rail and share a rail switch, so traffic on
one rail crosses one switch. Across rails it goes through a spine. `rail.ECMP`
lets each rail switch hash the packet header to choose it. Each new message
between the same two GPUs gets the next source port, so it may take another
spine, and the replies are hashed by the other rail switch on their own.

GPUs 0, 2, 4 and 6 each send a message of 100 packets of 1000 bytes, one per
microsecond, to a rail 1 GPU of the next server, and then do it again. Alone, a
message is done at 103 µs: 99 µs, then four links of 1 µs each, all 8 Gbit/s.
Two messages that hash to the same spine share the link from switch 12 to it,
which needs 200 µs for their 200 packets. In round 1 the four messages use only
spines 14 and 15, two on each. In round 2 the same pairs have new source ports,
get four different spines and all finish at 103 µs. No ACKs are sent here, so
the reply spine only shows where they would go.

Output:
    Same rail, GPU 0 to 2: [0, 12, 2]

    Round 1     data spine   reply spine   finished (µs)
      0 -> 3        15            16             202
      2 -> 5        15            15             203
      4 -> 7        14            17             202
      6 -> 1        14            15             203
    Round 2     data spine   reply spine   finished (µs)
      0 -> 3        14            17             103
      2 -> 5        15            14             103
      4 -> 7        16            14             103
      6 -> 1        17            17             103

    uv run python examples/rail_ecmp.py
"""

import simpy

from ns.packet.constant import ConstantSource
from ns.packet.sink import PacketSink
from ns.topos import rail
from ns.topos.network import Network

# Each message goes from rail 0 to rail 1 on the next server.
PAIRS = [(0, 3), (2, 5), (4, 7), (6, 1)]


def run(router: rail.ECMP, title: str) -> None:
    """Send one message for each pair, all at once, on an idle network."""
    env = simpy.Environment()
    graph = rail.build(gpus=8, gpus_per_server=2, nics_per_asw=4, psws=4)
    net = Network(env, graph, rate=8e9)  # bits/s, one byte per nanosecond

    routes, sinks = [], []
    for flow_id, (src, dst) in enumerate(PAIRS):
        # One call per message: it takes the next source port of this pair.
        path, reply = router.routes(src, dst)
        net.route(flow_id, path, reply_path=reply)
        routes.append((path, reply))

        sink = net.hosts[dst].receivers[flow_id] = PacketSink(env)
        sinks.append(sink)

        # 100,000 bytes at one 1000-byte packet per microsecond.
        ConstantSource(
            net.hosts[src], packet_size=1000, interval=1e-6, size=100_000, flow_id=flow_id
        )

    env.run()

    print(f"{title}     data spine   reply spine   finished (µs)")
    for flow_id, ((src, dst), (path, reply), sink) in enumerate(zip(PAIRS, routes, sinks)):
        # A path across rails: GPU, rail switch, spine, rail switch, GPU.
        finished = sink.last_arrival[flow_id] * 1e6
        print(f"  {src} -> {dst}{path[2]:>10}{reply[2]:>14}{finished:>16.0f}")


def main() -> None:
    graph = rail.build(gpus=8, gpus_per_server=2, nics_per_asw=4, psws=4)

    # One router for the whole run, since it counts the messages of each pair.
    router = rail.ECMP(graph)

    # GPUs 0 and 2 are on the same rail. (Asking a second router, so that this
    # look does not use up a source port of the first one.)
    path, _ = rail.ECMP(graph).routes(0, 2)
    print(f"Same rail, GPU 0 to 2: {path}\n")

    run(router, "Round 1")
    run(router, "Round 2")


if __name__ == "__main__":
    main()
