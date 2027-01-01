"""Why are bursts harder than an even stream? The same load, and a much longer queue.

    source, 0.5 Mbit/s on average --> port (1 Mbit/s) --> sink

Both sources send packets of 1000 bytes at half the rate of the link. The even one sends
one every 16 ms, and the link is free again after 8 ms, so no packet ever waits.

The other is on for a while, at 2 Mbit/s, and then silent, with lengths from a Pareto
distribution: most are short, some very long. The average is the same over a long time,
but while it is on, it sends twice what the link can carry, and the queue grows. On
periods last at least 50 ms and silent ones at least 150 ms, which are 150 and 450 ms on
average: on for a quarter of the time.

The output shows the rate that each source really had in 1000 s, and the delay of its
packets from the source to the sink.

Output:

    source   rate (Mbit/s)   mean delay (ms)   longest (ms)
    even             0.50             8             8
    on/off           0.54           492          6230

    uv run python examples/on_off_traffic.py
"""

import random
from collections.abc import Callable
from functools import partial
from statistics import mean

import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.sink import PacketSink
from ns.port.port import Port
from ns.utils.generators.pareto_onoff_generator import pareto_onoff_generator

SECONDS = 1000


def run(name: str, interval: Callable[[], float]) -> None:
    env = simpy.Environment()
    source = DistPacketGenerator(env, "source", interval, lambda: 1000, finish=SECONDS)
    source.out = port = Port(env, rate=1e6)
    port.out = sink = PacketSink(env)
    env.run()

    rate = 8 * sink.bytes_received[0] / SECONDS / 1e6
    waits = sink.waits[0]
    print(f"{name:7} {rate:13.2f} {mean(waits) * 1e3:13.0f} {max(waits) * 1e3:13.0f}")


def main() -> None:
    print("source   rate (Mbit/s)   mean delay (ms)   longest (ms)")
    run("even", lambda: 0.016)

    # The generator yields the time to the next packet. A source wants a function.
    random.seed(1)
    gaps = pareto_onoff_generator(on_min=0.05, off_min=0.15, on_rate=2e6, pktsize=1000)
    run("on/off", partial(next, gaps))


if __name__ == "__main__":
    main()
