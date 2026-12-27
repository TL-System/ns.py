"""DCTCP keeps a queue short where Reno fills it: one sender into a slower port.

    a (8 Gbit/s) --> queue (1 Gbit/s) --> wire (50 us) --> b
    a <---------------------------------- wire (50 us) <-- b

Reno learns of congestion only from a lost packet, so it grows its window (the bytes in flight)
until the queue overflows. DCTCP asks the switch to mark packets instead (ECN, explicit congestion
notification): here every packet that brings the waiting bytes to 20,000 or more is marked. The
receiver echoes the marks, and DCTCP shrinks its window in proportion to the fraction of marked
bytes, not by half.

The path holds about 1 Gbit/s x 108 us = 14 packets of 1000 bytes. Reno's window reaches
about 100 waiting + 14 before a drop, and half of that is still far more than 14, so its queue
never empties. DCTCP should hover around the 20 packet threshold.

The table shows the waiting packets (sampled after 50 ms), the drops and the goodput. Both fill
the link, but DCTCP's queue is several times shorter and it drops nothing.

Output:

              waiting packets        drops  Mbit/s
    sender    min  average  max
    TCPReno    42     76.0  100      4     998
    DCTCP      14     17.7   21      0     998

    uv run python examples/dctcp.py
"""

from collections.abc import Generator

import simpy

from ns.flow.cc import CongestionControl, TCPReno
from ns.flow.dctcp import DCTCP
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.port.wire import Wire
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer


def run(cc: CongestionControl, ecn: ECNRamp | None) -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)

    # The bottleneck: 1 Gbit/s with room for 100 waiting packets of 1000 bytes. With `ecn`, the
    # ramp's capacity sets the room; without it, `waiting_limit` does.
    queue = FIFOServer(env, 1e9, waiting_limit=100, ecn=ecn)

    # 50 us of wire each way.
    a.out = queue
    queue.out = to_b = Wire(env, 50e-6)
    to_b.out = b
    b.out = back = Wire(env, 50e-6)
    back.out = a

    b.receivers[0] = sink = TCPSink(env, host=b)
    TCPPacketGenerator(env, Flow(0, "a", "b"), cc, host=a)

    lengths = []

    def sample() -> Generator[simpy.Event]:
        """Look at the queue every 100 us, after the first 50 ms."""
        yield env.timeout(0.05)
        while True:
            lengths.append(queue.total_packets())
            yield env.timeout(100e-6)

    env.process(sample())
    env.run(until=0.15)

    # Bytes to Mbit/s over the whole 0.15 s.
    goodput = 8 * sink.bytes_delivered / 0.15 / 1e6
    print(
        f"{type(cc).__name__:8}  {min(lengths):3}  {sum(lengths) / len(lengths):7.1f}  "
        f"{max(lengths):3}  {queue.packets_dropped:5}  {goodput:6.0f}"
    )


def main() -> None:
    print("          waiting packets        drops  Mbit/s")
    print("sender    min  average  max")

    # Reno only learns of congestion when the full queue drops a packet.
    run(TCPReno(mss=1000, cwnd=2000), None)

    # DCTCP: equal thresholds make a step, so every packet that finds 20,000 bytes waiting
    # (itself included) is marked.
    step = ECNRamp(kmin=20_000, kmax=20_000, pmax=1, capacity=100_000)
    run(DCTCP(mss=1000), step)


if __name__ == "__main__":
    main()
