"""Adaptive routing picks a short queue for every packet: compare it with ECMP and spraying.

    0 --+                               +-- 1
    2 --+           +-- 4 spines --+    +-- 3
    4 --+--- leaf --+              +----+-- 5
    6 --+                               +-- 7

Four hosts at one switch each send 1 MB to a host at another switch, all at once. The two switches
are joined by four spines, and all links run at 100 Gbit/s, so there is just enough room for all.

With ECMP a hash gives each flow one path, and flows that share a path get a part of its rate. Here
two flows share one. With another seed each can get its own (try seed 2).
Spraying ("random") draws a path for every data packet. Its ACK follows that path back. With
adaptive routing (DRILL) each switch draws two outputs for each packet, including ACKs. It takes
the one with the fewest bytes among them and the output that it used last. Packets of one flow
can overtake each other, so the flows use RoCE with selective recovery, which keeps what arrives
early.

"Last flow" is when the slowest flow has all its acknowledgments. "Longest queue" is the most that
waited or was being sent at one output toward the spines, at the arrival of a packet.

Output:

                Last flow   Longest queue
    ECMP         164.3 us         75.0 kB
    random        90.2 us         26.0 kB
    adaptive      84.5 us          4.0 kB

    uv run python examples/adaptive_routing.py
"""

import simpy

from ns.flow.flow import Flow
from ns.packet.packet import Packet
from ns.packet.roce_generator import SelectiveRoCE
from ns.packet.roce_sink import SelectiveRoCESink
from ns.topos import rail
from ns.topos.network import Network
from ns.topos.routing import all_shortest_paths, ecmp
from ns.utils.recorder import Tap


def run(mode: str, seed: int = 1) -> tuple[float, float]:
    """Return the completion time in microseconds and the longest queue in kilobytes."""
    env = simpy.Environment()
    graph = rail.build(gpus=8, gpus_per_server=2, nics_per_asw=4, psws=4)
    net = Network(env, graph, rate=100e9, delay=500e-9, adaptive=mode == "adaptive")

    # Watch the outputs of the first switch that lead to a spine.
    leaf = next(iter(net.switches))
    longest = 0.0
    demux = net.switches[leaf].demux

    def watch(output):
        def put(packet: Packet):
            nonlocal longest
            result = output.put(packet)
            longest = max(longest, output.byte_size)
            return result

        return Tap(put)

    uplinks = {net.port_numbers[leaf, spine] for spine in list(net.switches)[2:]}
    demux.outs = [watch(out) if i in uplinks else out for i, out in enumerate(demux.outs)]

    senders = []
    for flow_id in range(4):
        src, dst = 2 * flow_id, 2 * flow_id + 1
        paths = all_shortest_paths(graph, src, dst)
        if mode == "ECMP":
            net.route(flow_id, ecmp(paths, flow_id, seed))
        elif mode == "random":
            net.spray(flow_id, paths, mode="random", seed=seed)
        else:
            net.route_adaptive(flow_id, paths, seed=seed)

        flow = Flow(flow_id, src, dst, size=1_000_000)
        sink = SelectiveRoCESink(env, host=net.hosts[dst], size=1_000_000, mtu=1000)
        senders.append(SelectiveRoCE(env, flow, host=net.hosts[src], sink=sink, rto=1e-3))

    # A sender's `action` fires when its last byte is acknowledged.
    env.run(until=env.all_of([sender.action for sender in senders]))
    return env.now * 1e6, longest / 1000


def main() -> None:
    print("            Last flow   Longest queue")
    for mode in ("ECMP", "random", "adaptive"):
        time, queue = run(mode)
        print(f"{mode:9} {time:8.1f} us {queue:12.1f} kB")


if __name__ == "__main__":
    main()
