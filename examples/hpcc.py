"""HPCC: four senders into one link, with the queue kept short by telemetry from the switch.

    host 1 --+
    host 2 --+
    host 3 --+--> switch 0 --> host 5
    host 4 --+

The switch writes a stamp into every data packet (in-band telemetry, INT): the bytes waiting,
the bytes it has sent and the link rate. The ACK brings the stamp back. From two stamps the
sender works out how full the link is, and sets its window (bytes in flight) and rate so that
the link is about 95% used and the queue stays almost empty. It does not wait for a loss or a
mark.

An empty network has a round trip of 6,160 ns: a 1008-byte frame (8 bytes of stamp) takes
1,008 ns on each of 2 links, a 72-byte ACK takes 72 ns on each of 2 links, and there is 4,000 ns
of wire. Without control each sender sends at 8 Gbit/s: 4 packets arrive per microsecond and 1
leaves, so the queue grows by 3 per microsecond until the senders are done at 256 us.

The table shows the waiting packets with and without HPCC, the maximum, and the data delivered in
600 us. Without control the queue reaches hundreds of packets. With HPCC it is at most 22, while the
first stamps are still on their way, and at most 3 from 50 us on. It delivers 3% less data, partly
the stamps and partly the 95% target.

Output:

    control  waiting packets at the switch, at (us)        bytes delivered
               10    20    50   100   300   500   max  by 600 us
    none       24    57   144   294   725   525   768     596000
    HPCC       22    14     2     1     1     2    22     579000

    uv run python examples/hpcc.py
"""

from collections.abc import Generator

import networkx as nx
import simpy

from ns.flow.flow import Flow
from ns.flow.hpcc import HPCC
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.scheduler.fifo import FIFOServer
from ns.topos.network import Network


def run(use_hpcc: bool) -> None:
    env = simpy.Environment()

    # A star: switch 0, senders 1 to 4 and receiver 5. Every link is 8 Gbit/s with 1 us of wire.
    graph = nx.star_graph(5)
    graph.nodes[0]["type"] = "switch"
    graph.add_nodes_from(range(1, 6), type="host")

    # `telemetry=True` makes the switch stamp each data frame with its queue and bytes sent.
    net = Network(env, graph, rate=8e9, delay=1e-6, telemetry=True)

    sinks = []
    for src in range(1, 5):
        net.route(src, [src, 0, 5])
        flow = Flow(src, src, 5, size=256_000)
        sinks.append(RoCESink(env, host=net.hosts[5], size=256_000))

        # The round trip of an empty network is 6,160 ns (see the docstring).
        cc = None
        if use_hpcc:
            cc = HPCC(base_rtt_ns=6160, max_rate=8e9, ai_bytes=100, int_bytes_per_hop=8)
        RoCEPacketGenerator(
            env, flow, host=net.hosts[src], mtu=1000, rto=10e-3, cc=cc, sink=sinks[-1]
        )

    # The switch output towards the receiver; with telemetry it is a FIFOServer.
    queue = net.ports[0, 5]
    assert isinstance(queue, FIFOServer)
    lengths = []

    def sample() -> Generator[simpy.Event]:
        """Count the waiting packets every microsecond, while data is still coming."""
        while True:
            lengths.append(queue.total_packets())
            yield env.timeout(1e-6)

    env.process(sample())
    env.run(until=600e-6)

    # Printed: the queue at chosen times (the sample index is the time in us), and its maximum.
    name = "HPCC" if use_hpcc else "none"
    columns = "  ".join(f"{lengths[us]:4}" for us in (10, 20, 50, 100, 300, 500))
    delivered = sum(sink.bytes_delivered for sink in sinks)
    print(f"{name:7}  {columns}  {max(lengths):4}  {delivered:9}")


def main() -> None:
    print("control  waiting packets at the switch, at (us)        bytes delivered")
    print("           10    20    50   100   300   500   max  by 600 us")
    run(use_hpcc=False)
    run(use_hpcc=True)


if __name__ == "__main__":
    main()
