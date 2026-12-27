"""A token bucket shaper slows a stream down to half of its rate.

    pg1 (flow_1) -----------------> ps
    pg2 (flow_2) --> shaper ------> ps

The two sources are identical: a 100-byte packet every 2.5 s (320 bit/s), from
7 s until 35 s, 12 packets each. flow_1 goes straight to the sink and shows what
the shaper receives. flow_2 passes through the shaper, whose tokens arrive at
160 bit/s (20 bytes/s) into a bucket of one packet. Once a packet has its
tokens, sending it at the peak rate of 224 bit/s takes another 3.57 s.

So the first packet leaves at 7 + 3.57 = 10.57 s, and the others follow every
5 s, the time it takes to earn 100 tokens. The last one leaves at 65.57 s. The
plot (token_bucket.png) ends at 44.5 s, so it shows only the first part of the
output stream.

    uv run python examples/token_bucket.py
"""

import matplotlib.pyplot as plt
import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.sink import PacketSink
from ns.shaper.token_bucket import TokenBucketShaper


def packet_arrival():
    """Seconds between two packets."""
    return 2.5


def packet_size():
    """Bytes in each packet."""
    return 100.0


env = simpy.Environment()

# Two equal sources, and one sink that tells them apart by their names.
pg1 = DistPacketGenerator(env, "flow_1", packet_arrival, packet_size, initial_delay=7.0, finish=35)

pg2 = DistPacketGenerator(env, "flow_2", packet_arrival, packet_size, initial_delay=7.0, finish=35)

ps = PacketSink(env, rec_flow_ids=False)

# Bytes to bits: the rate of one source in bit/s.
source_rate = 8.0 * packet_size() / packet_arrival()

# The token rate and the peak rate are in bit/s, the bucket size in bytes.
shaper = TokenBucketShaper(
    env, rate=0.5 * source_rate, peak=0.7 * source_rate, bucket_size=1.0 * packet_size()
)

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
fig.savefig("token_bucket.png")
plt.show()
