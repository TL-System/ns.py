"""Eight hosts send to one at once. What do a full queue, PFC, credits and trimming do?

    0 --+
    1 --+
    ... +--- switch ----- 8
    7 --+

Each host sends 200 kB to host 8, over links of 100 Gbit/s and 1 us. Eight links bring
data and one takes it away, so the queue to host 8 fills within microseconds. The flows
use RoCE with selective recovery and do not slow down.

dropping   The queue has room for 64 kB, and a packet that finds no room is lost. Its
           sender repeats it after a timeout, 1 ms at first.
PFC        From 24 kB of one sender on, the switch tells it to pause.
credits    Each sender may have 24 kB on the way and in the queue, and then waits.
trimming   The same queue as for dropping. What finds no room is cut down to its headers,
           and the receiver asks for it again.

All four must carry 1.6 MB over one link, which takes at least 0.13 ms.

Output:

               last flow   longest queue   dropped   timeouts   repeated
    dropping     6.076 ms           69 kB      1027         28       1027
    PFC          0.132 ms          393 kB         0          0          0
    credits      0.136 ms          176 kB         0          0          0
    trimming     0.141 ms           70 kB         0          0       1483

    uv run python examples/incast_side_by_side.py
"""

from typing import Any

import networkx as nx
import simpy

from ns.flow.flow import Flow
from ns.packet.roce_generator import SelectiveRoCE
from ns.packet.roce_sink import SelectiveRoCESink
from ns.scheduler.credit import Credit
from ns.scheduler.pfc import PFC
from ns.scheduler.trim import Trim
from ns.topos.network import Network

SENDERS, SIZE, FRAME = 8, 200_000, 4096

WAYS: dict[str, dict[str, Any]] = {
    "dropping": {"waiting_limit": 16},
    "PFC": {"pfc": PFC(24_000, 12_000, 64_000, reverse_delay=1e-6, host_links=True)},
    "credits": {"credit": Credit(6, FRAME, reverse_delay=1e-6)},
    "trimming": {"waiting_limit": 16, "trim": Trim(capacity=64_000)},
}


def run(options: dict[str, Any]) -> tuple[Any, list[SelectiveRoCE], list[tuple[float, float]]]:
    """Return the queue to host 8, the senders, and the bytes in the queue over time."""
    env = simpy.Environment()
    graph = nx.star_graph(["switch", *range(SENDERS + 1)])
    nx.set_node_attributes(graph, "host", "type")
    graph.nodes["switch"]["type"] = "switch"
    net = Network(env, graph, rate=100e9, delay=1e-6, **options)

    senders = []
    for src in range(SENDERS):
        net.route(src, [src, "switch", SENDERS])
        sink = SelectiveRoCESink(env, host=net.hosts[SENDERS], size=SIZE, mtu=FRAME)
        flow = Flow(src, src, SENDERS, size=SIZE)
        senders.append(SelectiveRoCE(env, flow, host=net.hosts[src], sink=sink, rto=1e-3))

    # The buffer of the output to host 8, with the packet that is being sent.
    queue = net.switches["switch"].egress_ports[net.port_numbers["switch", SENDERS]]
    waiting = [(0.0, 0.0)]
    done = env.all_of([sender.action for sender in senders])
    while not done.processed:
        env.step()
        waiting.append((env.now, queue.byte_size))
    return queue, senders, waiting


def main() -> None:
    print("           last flow   longest queue   dropped   timeouts   repeated")
    for name, options in WAYS.items():
        queue, senders, waiting = run(options)
        print(
            f"{name:9} {waiting[-1][0] * 1e3:8.3f} ms"
            f" {max(size for _, size in waiting) / 1e3:12.0f} kB {queue.packets_dropped:9}"
            f" {sum(s.timeouts for s in senders):10} {sum(s.retransmissions for s in senders):10}"
        )


if __name__ == "__main__":
    main()
