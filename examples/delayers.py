"""What does a packet wait for besides the link? Jitter, and a slow protocol stack.

    five packets, 1 ms apart --> delayer --> sink

`Delayer` holds each packet for a random time, here up to 4 ms, like the jitter of a real
network. No packet overtakes another, so one with a short delay may have to wait for the
one before it, and then both arrive together (here the third and the fourth).

`StackDelayer` is a computer that works on one packet at a time, at a speed in bytes per
second. At 500,000 bytes/s a packet of 1000 bytes needs 2 ms. Packets come every 1 ms, so
they queue: each waits 1 ms longer than the one before.

Output:

    Delayer
      arrivals (ms):  1.81  3.24  5.70  5.70  6.03
      delays (ms):    1.81  2.24  3.70  2.70  2.03
    StackDelayer
      arrivals (ms):  2.00  4.00  6.00  8.00 10.00
      delays (ms):    2.00  3.00  4.00  5.00  6.00

    uv run python examples/delayers.py
"""

import random

import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.sink import PacketSink
from ns.utils.delayer import Delayer, StackDelayer


def main() -> None:
    random.seed(11)  # Delayer draws from Python's own generator
    for name in ("Delayer", "StackDelayer"):
        env = simpy.Environment()
        source = DistPacketGenerator(env, "source", lambda: 1e-3, lambda: 1000, size=5000)
        delayer = Delayer(env, 4e-3) if name == "Delayer" else StackDelayer(env, 500_000)
        source.out = delayer
        delayer.out = sink = PacketSink(env)
        env.run()

        print(name)
        print("  arrivals (ms):", *(f"{t * 1e3:5.2f}" for t in sink.arrivals[0]))
        print("  delays (ms):  ", *(f"{t * 1e3:5.2f}" for t in sink.waits[0]))


if __name__ == "__main__":
    main()
