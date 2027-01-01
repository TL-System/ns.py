"""Can voice go first, and data still share the rest by weights? SP in front of DRR.

    voice ----------> port --------------------+
                                               +--> SP of the link (12 Mbit/s)
    data a (3) --> port --+--> DRR of data ----+
    data b (1) --> port --+

Voice sends a packet of 200 bytes every 1.6 ms, which is 1 Mbit/s. Each data flow offers
12 Mbit/s in packets of 1000 bytes. At the link, static priority takes a voice packet
before any data. The DRR scheduler gives the 11 Mbit/s that are left to a and b as 3 to
1: 8.25 and 2.75 Mbit/s. Each level has the discipline that it needs.

A packet that is being sent is never interrupted. So voice waits for at most one data
packet, 0.67 ms, and needs 0.13 ms itself: 0.8 ms at most. If all three flows share one
queue of 24 places instead, voice waits behind the data.

Output:

    one queue
      voice    0.48 Mbit/s, at most 14.80 ms
      data a   9.89 Mbit/s, at most 14.80 ms
      data b   1.62 Mbit/s, at most 14.80 ms
    two levels
      voice    1.00 Mbit/s, at most  0.67 ms
      data a   8.25 Mbit/s, at most  7.87 ms
      data b   2.74 Mbit/s, at most 25.33 ms

    uv run python examples/two_level_priority.py
"""

import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.port.port import Port
from ns.scheduler.credit import Credit
from ns.scheduler.drr import DRRServer
from ns.scheduler.sp import SPServer

RATE = 12e6
FLOWS = {"voice": (1.6e-3, 200), "data a": (8000 / RATE, 1000), "data b": (8000 / RATE, 1000)}


def group(packet: Packet) -> str:
    return str(packet.flow_id).split()[0]


def run(levels: bool) -> PacketSink:
    """Send for one second through the two schedulers, or through one queue."""
    env = simpy.Environment()
    sink = PacketSink(env)
    if levels:
        link = SPServer(env, RATE, {"voice": 2, "data": 1}, flow_classes=group, zero_buffer=True)
        link.out = sink
        data = DRRServer(
            env,
            RATE,
            {"data a": 3, "data b": 1},
            zero_buffer=True,
            zero_downstream_buffer=True,
            credit=Credit(4, unit_bytes=1000),
        )
        data.out = link
        entries = {}
        for flow in FLOWS:
            entries[flow] = Port(env, rate=0, qlimit=8, zero_downstream_buffer=True)
            entries[flow].out = link if flow == "voice" else data
    else:
        queue = Port(env, RATE, qlimit=24)
        queue.out = sink
        entries = dict.fromkeys(FLOWS, queue)

    for flow, (gap, size) in FLOWS.items():
        source = DistPacketGenerator(
            env, flow, lambda gap=gap: gap, lambda size=size: size, finish=1, flow_id=flow
        )
        source.out = entries[flow]
    env.run(until=1)
    return sink


def main() -> None:
    for name, levels in (("one queue", False), ("two levels", True)):
        sink = run(levels)
        print(name)
        for flow in FLOWS:
            rate = sink.bytes_received[flow] * 8 / 1e6
            print(f"  {flow:7} {rate:5.2f} Mbit/s, at most {max(sink.waits[flow]) * 1e3:5.2f} ms")


if __name__ == "__main__":
    main()
