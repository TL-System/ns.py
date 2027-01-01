"""Why does the limit of my port never act? `zero_downstream_buffer` makes it count the chain.

    flows 0 and 1 --> port with 4 places --> WFQ scheduler (8 Mbit/s) --> sink

The port gives its packets on at once (rate 0), and they wait in the scheduler. So the
port is always empty, and its limit of 4 packets never acts. With two flags the stages
share one buffer: `zero_downstream_buffer=True` on the port keeps the place of a packet
until a later stage has sent it, and `zero_buffer=True` on the scheduler says that this
stage has no places of its own.

Each flow sends a packet of 1000 bytes every 0.5 ms, which is four times what the link can
carry. Without the flags nothing is dropped and the queue grows as long as the sources
send. With them there are never more than 4 packets in the chain.

Output:

    two separate stages
      dropped 0, delivered 12
      most packets in the chain: 10
      the last one arrives at 12 ms
    one buffer for both stages
      dropped 6, delivered 6
      most packets in the chain: 4
      the last one arrives at 6 ms

    uv run python examples/shared_buffer.py
"""

from collections.abc import Generator

import simpy

from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.port.port import Port
from ns.scheduler.wfq import WFQServer


def source(env: simpy.Environment, out: Port) -> Generator[simpy.Event]:
    """Six times, 0.5 ms apart, send one packet of each flow."""
    for number in range(6):
        for flow_id in (0, 1):
            out.put(Packet(env.now, 1000, number, flow_id=flow_id))
        yield env.timeout(0.5e-3)


def run(shared: bool) -> None:
    env = simpy.Environment()
    port = Port(env, rate=0, qlimit=4, zero_downstream_buffer=shared)
    port.out = server = WFQServer(env, 8e6, [1, 3], zero_buffer=shared)
    server.out = sink = PacketSink(env)
    env.process(source(env, port))

    # Look at the chain after every event: waiting packets, and the one being sent.
    most = 0
    while env.peek() < float("inf"):
        env.step()
        most = max(most, server.total_packets() + (server.packet_in_service() is not None))

    print("one buffer for both stages" if shared else "two separate stages")
    print(f"  dropped {port.packets_dropped}, delivered {sum(sink.packets_received.values())}")
    print(f"  most packets in the chain: {most}")
    print(f"  the last one arrives at {max(sink.arrivals[0] + sink.arrivals[1]) * 1e3:.0f} ms")


def main() -> None:
    run(shared=False)
    run(shared=True)


if __name__ == "__main__":
    main()
