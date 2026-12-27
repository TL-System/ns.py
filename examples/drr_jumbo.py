"""DRR with jumbo frames of 9000 bytes next to ordinary packets of 1500 bytes.

    jumbo_pg --> splitter_0 --out1--> server --> sink
                      |                 ^
                     out2               |
                      v                 |
                 input_tap_0            |
    mtu_pg ----> splitter_1 --out1------+
                      |
                     out2
                      v
                 input_tap_1

The taps record what arrives at the server, and the sink what leaves it.

DRR gives each flow, in each round, a quantum of 1500 bytes of credit (the
weights are equal), and sends a packet once its flow's credit covers it. A jumbo
frame needs six rounds of credit. These rounds take no time, so the link never
waits for them.

The link (10 Gbit/s) is far faster than the sources: 36 Mbit/s of jumbo frames
(one every 2 ms) and 8 Mbit/s of 1500-byte packets (one every 1.5 ms). So the
flows meet only when both send at the same instant, every 6 ms from 0 on. Then
the small packet goes first, although it is flow 1, and the jumbo frame leaves
8.4 µs after it arrived instead of 7.2 µs. At all other times each packet finds
the link idle. The plot (drr_jumbo.png) cannot show such small delays.

    uv run python examples/drr_jumbo.py
"""

import matplotlib.pyplot as plt
import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.sink import PacketSink
from ns.scheduler.drr import DRRServer
from ns.utils.splitter import Splitter


def jumbo_arrival():
    """Seconds between two jumbo frames."""
    return 0.002


def mtu_arrival():
    """Seconds between two ordinary packets."""
    return 0.0015


def jumbo_size():
    """Bytes in a jumbo frame."""
    return 9000.0


def mtu_size():
    """Bytes in an ordinary packet, the usual MTU (largest size) of Ethernet."""
    return 1500.0


env = simpy.Environment()

# Both sources run for 50 ms.

jumbo_pg = DistPacketGenerator(
    env,
    "jumbo_flow",
    jumbo_arrival,
    jumbo_size,
    initial_delay=0.0,
    finish=0.05,
    flow_id=0,
)

mtu_pg = DistPacketGenerator(
    env,
    "mtu_flow",
    mtu_arrival,
    mtu_size,
    initial_delay=0.0,
    finish=0.05,
    flow_id=1,
)

# The two taps before the server, and the sink after it.
input_tap_0 = PacketSink(env)
input_tap_1 = PacketSink(env)
sink = PacketSink(env)

# The link rate in bit/s, and a weight of 1 for each of flows 0 and 1.
server_rate = 10e9
server = DRRServer(env, server_rate, [1, 1], debug=False)

splitter_0 = Splitter()
splitter_1 = Splitter()

# Each splitter sends a flow to the server and a copy to its tap.
jumbo_pg.out = splitter_0
mtu_pg.out = splitter_1

splitter_0.out1 = server
splitter_0.out2 = input_tap_0
splitter_1.out1 = server
splitter_1.out2 = input_tap_1

server.out = sink

env.run(until=0.1)

# Times in seconds.
print("Arrivals at DRR input, flow 0 (jumbo):")
print(input_tap_0.arrivals[0])

print("Arrivals at DRR input, flow 1 (mtu):")
print(input_tap_1.arrivals[1])

print("Departures at sink, flow 0 (jumbo):")
print(sink.arrivals[0])

print("Departures at sink, flow 1 (mtu):")
print(sink.arrivals[1])

# The credit that each flow gains per round.
print("Final DRR base quantum (bytes):", server.base_quantum)
print("Per-flow quanta:", server.quantum)

# Arrivals above and departures below, one line per packet.
fig, (ax1, ax2) = plt.subplots(nrows=2, ncols=1, sharex=True)
ax1.vlines(input_tap_0.arrivals[0], 0.0, 1.0, colors="g", linewidth=2.0, label="Flow 0")
ax1.vlines(input_tap_1.arrivals[1], 0.0, 0.7, colors="r", linewidth=2.0, label="Flow 1")
ax1.set_title("Arrival times at DRR switch (before service)")
ax1.set_ylim([0, 1.5])
ax1.set_xlim([0, max(sink.arrivals[0] + sink.arrivals[1]) + 0.01])
ax1.grid(True)
ax1.legend()

ax2.vlines(sink.arrivals[0], 0.0, 1.0, colors="g", linewidth=2.0, label="Flow 0")
ax2.vlines(sink.arrivals[1], 0.0, 0.7, colors="r", linewidth=2.0, label="Flow 1")
ax2.set_title("Departure times from DRR switch")
ax2.set_xlabel("time")
ax2.set_ylim([0, 1.5])
ax2.set_xlim([0, max(sink.arrivals[0] + sink.arrivals[1]) + 0.01])
ax2.grid(True)
ax2.legend()

fig.savefig("drr_jumbo.png")
plt.show()
