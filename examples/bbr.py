"""BBR beside CUBIC: how much data arrives, and how late, on a path with a long queue.

    a --> 100 Mbit/s port with room for 150 packets --> 5 ms of wire --> b
    a <------------------------------ 5 ms of wire <------------------- b

About 85 packets of 1,500 bytes in flight fill this path. CUBIC sends more and more until the queue
is full and a packet is lost, so most packets wait behind many others. BBR measures the bandwidth and
the round-trip time and stays near what they need. If the wire damages one packet in a hundred, CUBIC
takes each loss for congestion and slows down. BBR hardly does, because less than 2% are lost. What it
misses is the time after a packet was lost twice, which waits for the retransmission timer.

Each flow runs alone for 5 seconds. The columns are the rate at which data arrives, the median time
from the first transmission of a packet to its arrival, and the packets that the port dropped.

Output:

    0% lost on the wire
        CUBIC   97.4 Mbit/s   16.4 ms     1
        BBR     98.5 Mbit/s    5.1 ms     0
    1% lost on the wire
        CUBIC   13.3 Mbit/s    5.1 ms     0
        BBR     81.1 Mbit/s    5.1 ms     0

    uv run python examples/bbr.py
"""

import random
from statistics import median

import simpy

from ns.flow.bbr import BBR
from ns.flow.cubic import TCPCubic
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.tcp_sack import SackSink, SackTCP
from ns.port.port import Port
from ns.port.wire import Wire

MSS = 1460


def run(name: str, cc: BBR | TCPCubic, loss: float) -> None:
    random.seed(1)
    env = simpy.Environment()
    a, b = Host(env, 1e9), Host(env, 1e9)
    port = Port(env, 100e6, qlimit=150)
    there, back = Wire(env, 5e-3, loss_dist=lambda **_: loss), Wire(env, 5e-3)
    a.out, port.out, there.out, b.out, back.out = port, there, b, back, a

    b.receivers[0] = sink = SackSink(env, host=b)
    SackTCP(env, Flow(0, "a", "b", size=1_000_000_000), cc, host=a)
    env.run(until=5)

    rate = sink.bytes_delivered * 8 / 5 / 1e6
    delay = median(sink.waits[0]) * 1000
    print(f"    {name:6} {rate:5.1f} Mbit/s {delay:6.1f} ms {port.packets_dropped:5}")


def main() -> None:
    for loss in (0.0, 0.01):
        print(f"{loss:.0%} lost on the wire")
        run("CUBIC", TCPCubic(mss=MSS, cwnd=10 * MSS), loss)
        run("BBR", BBR(mss=MSS), loss)


if __name__ == "__main__":
    main()
