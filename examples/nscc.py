"""NSCC, the congestion control of Ultra Ethernet, in an incast with packet trimming.

    0 --+
    1 --+
    ... +--- switch ----- 8
    7 --+

Eight hosts each send 1 MB to host 8, over links of 100 Gbit/s. The switch marks packets that leave a
queue behind them, and cuts packets that find no room down to their headers.

At a fixed rate every sender keeps sending at 100 Gbit/s, although each gets only an eighth of the
last link. The queue stays full, and most packets are trimmed and sent again, some of them many
times. With NSCC each sender starts with a window of 1.5 bandwidth-delay products, which is also too
much for eight. Marks, delays and trimmed packets then make the windows smaller.

"Mean queue" is the mean of the data waiting for the last link, looked at once per microsecond.

Output:

                  Last flow    Trimmed    Mean queue
    fixed rate      0.71 ms      11277      283.1 kB
    NSCC            0.67 ms         85       52.5 kB

    uv run python examples/nscc.py
"""

import networkx as nx
import simpy

from ns.flow.flow import Flow
from ns.flow.nscc import NSCC
from ns.packet.roce_generator import SelectiveRoCE
from ns.packet.roce_sink import SelectiveRoCESink
from ns.scheduler.base import Scheduler
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.trim import Trim
from ns.topos.network import Network

SENDERS = 8
SIZE = 1_000_000
RATE = 100e9
MTU = 4096

# Two links of 1 us each way, and the time to send a packet twice and an ACK of 64 bytes twice.
BASE_RTT_NS = 4 * 1000 + 2 * 328 + 2 * 6
BDP = int(RATE * BASE_RTT_NS / 8e9)


def run(nscc: bool) -> tuple[float, int, float]:
    """Return the completion time in ms, the trimmed packets and the mean queue in kB."""
    env = simpy.Environment()
    graph = nx.Graph()
    graph.add_nodes_from(range(SENDERS + 1), type="host")
    graph.add_node("switch", type="switch")
    graph.add_edges_from((host, "switch") for host in range(SENDERS + 1))

    # The recommended thresholds, relative to the bandwidth-delay product.
    ramp = ECNRamp(BDP // 5, 4 * BDP // 5, pmax=1, capacity=5 * BDP, mark_at="departure")
    net = Network(env, graph, rate=RATE, delay=1e-6, ecn=ramp, trim=Trim(capacity=BDP))

    senders = []
    for src in range(SENDERS):
        net.route(src, [src, "switch", SENDERS])
        sink = SelectiveRoCESink(env, host=net.hosts[SENDERS], size=SIZE, mtu=MTU)
        flow = Flow(src, src, SENDERS, size=SIZE)
        cc = NSCC(BASE_RTT_NS) if nscc else None
        senders.append(
            SelectiveRoCE(
                env, flow, host=net.hosts[src], sink=sink, rto=1e-3, retry_limit=100_000, cc=cc
            )
        )

    port = net.ports["switch", SENDERS]
    assert isinstance(port, Scheduler)
    queues = []

    def watch(port: Scheduler):
        while True:
            yield env.timeout(1e-6)
            queues.append(sum(port.byte_size(flow) for flow in range(SENDERS)))

    env.process(watch(port))
    env.run(until=env.all_of([sender.action for sender in senders]))
    return env.now * 1e3, port.packets_trimmed, sum(queues) / len(queues) / 1e3


def main() -> None:
    print("              Last flow    Trimmed    Mean queue")
    for name, nscc in (("fixed rate", False), ("NSCC", True)):
        time, trimmed, queue = run(nscc)
        print(f"{name:10} {time:9.2f} ms {trimmed:10d} {queue:10.1f} kB")


if __name__ == "__main__":
    main()
