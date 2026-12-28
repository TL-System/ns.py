"""Cut packets that find no room down to their headers: an incast with and without trimming.

    0 --+
    1 --+
    ... +--- switch ----- 8
    7 --+

Eight hosts each send 200 kB to host 8 at the same time, over links of 100 Gbit/s. The queue to host
8 has room for 16 packets of 4 kB, so most of the first packets find it full.

Without trimming the switch drops them. The senders use RoCE with selective recovery and learn of
the losses only when their timeout of 1 ms expires. With trimming the switch sends the headers of
these packets on, ahead of all data. The receiver asks for each packet with a NACK, and its sender
repeats it one round trip later.

"Repeats" counts the packets that were sent again. The senders do not slow down, so a packet can be
trimmed several times, but the link to host 8 has data to send almost all the time: 1.6 MB take
0.13 ms. Each NACK for the first missing packet counts as a retry. This is why the retry limit is so
high.

Output:

                    Last flow   Timeouts   Repeats
    dropping          6.08 ms         28      1027
    trimming          0.14 ms          0      1483

    uv run python examples/trimming.py
"""

import networkx as nx
import simpy

from ns.flow.flow import Flow
from ns.packet.roce_generator import SelectiveRoCE
from ns.packet.roce_sink import SelectiveRoCESink
from ns.scheduler.trim import Trim
from ns.topos.network import Network

SENDERS = 8
SIZE = 200_000


def run(trim: Trim | None) -> tuple[float, int, int]:
    """Return the completion time in milliseconds, the timeouts and the repeated packets."""
    env = simpy.Environment()
    graph = nx.Graph()
    graph.add_nodes_from(range(SENDERS + 1), type="host")
    graph.add_node("switch", type="switch")
    graph.add_edges_from((host, "switch") for host in range(SENDERS + 1))
    net = Network(env, graph, rate=100e9, delay=1e-6, waiting_limit=16, trim=trim)

    senders = []
    for src in range(SENDERS):
        net.route(src, [src, "switch", SENDERS])
        sink = SelectiveRoCESink(env, host=net.hosts[SENDERS], size=SIZE, mtu=4096)
        flow = Flow(src, src, SENDERS, size=SIZE)
        senders.append(
            SelectiveRoCE(env, flow, host=net.hosts[src], sink=sink, rto=1e-3, retry_limit=5000)
        )

    # `action` is True when the last byte is acknowledged, and False after too many retries.
    env.run(until=env.all_of([sender.action for sender in senders]))
    assert all(sender.action.value for sender in senders)
    timeouts = sum(sender.timeouts for sender in senders)
    return env.now * 1e3, timeouts, sum(sender.retransmissions for sender in senders)


def main() -> None:
    print("                Last flow   Timeouts   Repeats")
    for name, trim in (("dropping", None), ("trimming", Trim(capacity=100_000))):
        time, timeouts, repeats = run(trim)
        print(f"{name:12} {time:9.2f} ms {timeouts:10d} {repeats:9d}")


if __name__ == "__main__":
    main()
