"""What does RED change in front of a fair scheduler? RED and tail drop, side by side.

    flow 0 --> buffer 0 --+
                          +--> WFQ (8000 bit/s) --> sink
    flow 1 --> buffer 1 --+

Each flow sends 200 packets of 1000 bytes, one a second, so the two offer twice what
the link can carry. Each has a buffer of 8 packets. A packet keeps its place there until
the WFQ server has sent it (`zero_downstream_buffer` and `zero_buffer`), so the buffer
sees the whole queue although the packets wait in the scheduler. In the second run
the buffers are `REDPort` objects.

Both lose about half of the packets, because the link is the same. Tail drop loses a
packet only when the buffer is full, so the buffer stays full. An accepted packet is the
eighth, each of the eight takes 2 s, and the first is half sent: 15 s. RED drops at
random when the average queue is above 2 packets and always from 6 on, so the queue
stays shorter.

Output:

                flow   dropped   delivered   average delay   longest
    tail drop      0        93         107          14.0 s      15 s
    tail drop      1        93         107          14.1 s      15 s
    RED            0        98         102           8.5 s      13 s
    RED            1        97         103           8.4 s      12 s

    uv run python examples/red_wfq.py
"""

import random
from statistics import mean

import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.sink import PacketSink
from ns.port.port import Port
from ns.port.red_port import REDPort
from ns.scheduler.wfq import WFQServer


def run(red: bool) -> tuple[list[Port], PacketSink]:
    """Send both flows through the chain, and return its buffers and the sink."""
    random.seed(1)
    env = simpy.Environment()
    server = WFQServer(env, 8000, weights=[1, 1], zero_buffer=True)
    server.out = sink = PacketSink(env)

    buffers = []
    for flow in (0, 1):
        # With rate 0, a buffer takes no time. Only the server sends.
        if red:
            buffer = REDPort(
                env,
                rate=0,
                qlimit=8,
                min_threshold=2,
                max_threshold=6,
                max_probability=0.8,
                weight_factor=2,
                zero_downstream_buffer=True,
            )
        else:
            buffer = Port(env, rate=0, qlimit=8, zero_downstream_buffer=True)
        buffer.out = server
        source = DistPacketGenerator(env, flow, lambda: 1, lambda: 1000, finish=200, flow_id=flow)
        source.out = buffer
        buffers.append(buffer)
    env.run()
    return buffers, sink


def main() -> None:
    print("            flow   dropped   delivered   average delay   longest")
    for name, red in (("tail drop", False), ("RED", True)):
        buffers, sink = run(red)
        for flow, buffer in enumerate(buffers):
            waits = sink.waits[flow]
            print(
                f"{name:9} {flow:6} {buffer.packets_dropped:9} {len(waits):11}"
                f" {mean(waits):13.1f} s {max(waits):7.0f} s"
            )


if __name__ == "__main__":
    main()
