"""Weighted round robin (WRR) shares packets, not bytes, so large packets win.

    flow 0: 1500-byte packets --+
                                +--> server (8 Gbit/s = 1 byte per ns) --> sink
    flow 1:  500-byte packets --+

WRR visits the flows in turn and lets each send as many packets as its weight
says. It never looks at their sizes. Deficit round robin (DRR) is the fix: each
flow gets an allowance in bytes (1500 per round here) and keeps what it does not
use. Both flows always have packets waiting, and we count what left in 24 µs,
which is time for 24,000 bytes.

With weights 1 and 1, one WRR round is 1500 + 500 = 2000 bytes in 2 µs, so 12
rounds fit: 12 packets each, which is 18,000 bytes for flow 0 and 6,000 for flow 1.
One DRR round is one packet of flow 0 and three of flow 1, 3000 bytes in 3 µs, so
8 rounds fit: 12,000 bytes each. WRR with weights 1 and 3 reaches the same, but
only because we knew the packet sizes when we chose the weights.

The output counts the packets and bytes of each flow that reached the sink.

Output:

    server  weights  packets 0, 1   bytes 0, 1
    WRR     1, 1        12, 12     18000,  6000
    DRR     1, 1         8, 24     12000, 12000
    WRR     1, 3         8, 24     12000, 12000

    uv run python examples/wrr.py
"""

import simpy

from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.scheduler.drr import DRRServer
from ns.scheduler.wrr import WRRServer

SIZES = (1500, 500)  # bytes per packet of flow 0 and flow 1
RATE = 8e9  # bits/s, which is 1 byte per ns


def share(server_class: type[WRRServer | DRRServer], weights: list[int]) -> None:
    """Run one scheduler for 24 µs and print what each flow got through."""
    env = simpy.Environment()
    server = server_class(env, RATE, weights)
    server.out = sink = PacketSink(env)

    # Queue far more than can leave in 24 µs, so that neither flow runs dry.
    for flow, size in enumerate(SIZES):
        for number in range(100):
            server.put(Packet(0, size, number, flow_id=flow))

    # Stop 1 ns after 24 µs, to include the packet that finishes right then.
    env.run(until=24.001e-6)

    name = server_class.__name__.removesuffix("Server")
    packets = [sink.packets_received[flow] for flow in (0, 1)]
    sent = [sink.bytes_received[flow] for flow in (0, 1)]
    print(
        f"{name}     {weights[0]}, {weights[1]}      {packets[0]:4}, {packets[1]:2}"
        f"     {sent[0]:5}, {sent[1]:5}"
    )


def main() -> None:
    print("server  weights  packets 0, 1   bytes 0, 1")

    # Equal weights: WRR favors the large packets, DRR does not.
    share(WRRServer, [1, 1])
    share(DRRServer, [1, 1])

    # Three small packets per large one evens out the bytes.
    share(WRRServer, [1, 3])


if __name__ == "__main__":
    main()
