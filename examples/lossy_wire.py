"""A wire that loses packets and delays them by a random time, like a wireless link.

    source --> wire (5 to 15 ms, loses 10%) --> sink

`Wire` takes a number for a fixed delay, or a function that returns the delay of
the next packet. Its `loss_dist` is a function too: it gets the packet ID and
returns the probability that this packet is lost. So `lambda packet_id: 0.1` loses
one packet in ten, and `lambda packet_id: packet_id == 7` loses exactly number 7.

The delays are drawn evenly between 5 and 15 ms, so 10 ms on average. A packet never
overtakes another one on the wire: if it draws a short delay, it waits for the one
before it. With 20 ms between packets that cannot happen, and the average is 10 ms.
With 1 ms between them more than half of the packets have to wait, and the average grows.

The output shows how many of 10,000 packets were lost, the average delay, and how
many packets arrived together with the one before because they had to wait for it.

Output:

    interval (ms)   sent   lost   average delay (ms)   held back
               20  10000   1041                 10.0           0
                1  10000   1041                 11.8        5054

    uv run python examples/lossy_wire.py
"""

import random
from itertools import pairwise

import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.sink import PacketSink
from ns.port.wire import Wire

PACKETS = 10_000


def run(interval: float) -> None:
    """Send packets `interval` seconds apart, and print what the wire did to them."""

    # The same random numbers in every run of this script.
    random.seed(1)
    env = simpy.Environment()

    # The first packet leaves at time 0. Stop half an interval after the last one.
    source = DistPacketGenerator(
        env,
        "source",
        arrival_dist=lambda: interval,
        size_dist=lambda: 1000,  # bytes
        finish=(PACKETS - 0.5) * interval,
    )

    # Seconds of delay, and a probability of loss that is the same for all packets.
    source.out = wire = Wire(
        env,
        delay_dist=lambda: random.uniform(0.005, 0.015),
        loss_dist=lambda packet_id: 0.1,
    )
    wire.out = sink = PacketSink(env, rec_flow_ids=False)

    env.run()

    # The sink files its records under the ID of the source.
    delays, arrivals = sink.waits["source"], sink.arrivals["source"]
    lost = source.packets_sent - len(arrivals)
    held = sum(first == second for first, second in pairwise(arrivals))

    print(
        f"{interval * 1000:13.0f}  {source.packets_sent:5}  {lost:5}"
        f"  {sum(delays) / len(delays) * 1000:19.1f}  {held:10}"
    )


def main() -> None:
    print("interval (ms)   sent   lost   average delay (ms)   held back")
    run(interval=0.020)
    run(interval=0.001)


if __name__ == "__main__":
    main()
