"""A two-rate shaper delays a stream and colors each packet.

    pg1 (flow_1) -----------------> ps
    pg2 (flow_2) --> shaper ------> ps

Both sources send a 1500-byte packet every 2.5 s (4800 bit/s), from 7 s until
35 s. flow_2 passes through a shaper with two token buckets of one packet each:

- the committed rate, CIR = 2400 bit/s, is the promised rate;
- the peak rate, PIR = 3840 bit/s, is the most that the shaper lets through.

A packet is green if both buckets have enough tokens, yellow if only the peak
bucket does, and red if it must wait for the peak bucket. Only the peak bucket
ever delays a packet. The first packet finds both buckets full: it is green and
leaves at once. The source is faster than PIR, so every later packet is red, and
they leave every 1500 * 8 / 3840 = 3.125 s. No packet is yellow in this run.
The debug messages call the shaped flow "flow 0", which is its flow ID.

The plot is saved as two_rate_token_bucket.png.

    uv run python examples/two_rate_token_bucket.py
"""

import matplotlib.pyplot as plt
import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.sink import PacketSink
from ns.shaper.two_rate_token_bucket import TwoRateTokenBucketShaper


def packet_arrival():
    """Seconds between two packets."""
    return 2.5


def packet_size():
    """Bytes in each packet."""
    return 1500.0


env = simpy.Environment()

# Two equal sources, and one sink that tells them apart by their names.
pg1 = DistPacketGenerator(env, "flow_1", packet_arrival, packet_size, initial_delay=7.0, finish=35)
pg2 = DistPacketGenerator(env, "flow_2", packet_arrival, packet_size, initial_delay=7.0, finish=35)
ps = PacketSink(env, rec_flow_ids=False)

# Rates are in bit/s and burst sizes (CBS, PBS) in bytes.
source_rate = 8.0 * packet_size() / packet_arrival()
cir = 0.5 * source_rate
cbs = 1.0 * packet_size()
pir = 0.8 * source_rate
pbs = 1.0 * packet_size()

# With `debug`, the shaper prints the color of every packet.
shaper = TwoRateTokenBucketShaper(env, cir, cbs, pir, pbs, debug=True)

# Only flow_2 is shaped.
pg1.out = ps
pg2.out = shaper
shaper.out = ps

env.run(until=100)

print(f"Packet arrival times in flow 1: {ps.arrivals['flow_1']}")
print(f"Packet arrival times in flow 2: {ps.arrivals['flow_2']}")

# One vertical line per arrival at the sink, shorter for the shaped stream.
fig, axis = plt.subplots()

axis.vlines(
    ps.arrivals["flow_1"],
    0.0,
    1.0,
    colors="g",
    linewidth=2.0,
    label="input stream of packets",
)
axis.vlines(
    ps.arrivals["flow_2"],
    0.0,
    0.7,
    colors="r",
    linewidth=2.0,
    label="output stream of packets",
)

axis.set_title("Arrival times")
axis.set_xlabel("time")
axis.set_ylim((0, 1.5))
axis.set_xlim((0, max(ps.arrivals["flow_1"]) + 10))
axis.legend()
fig.savefig("two_rate_token_bucket.png")
plt.show()
