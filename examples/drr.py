"""Deficit Round Robin (DRR) shares one link between two flows with weights 1 and 2.

    pg1 (flow 0) --> splitter_1 --out1--+
                         |              |
                        out2            +--> drr_server --> ps
                         v              |
                      sink_1            |
    pg2 (flow 1) --> splitter_2 --out1--+
                         |
                        out2
                         v
                      sink_2

A splitter sends each packet both ways, so sink_1 and sink_2 record what arrives
at the server, and ps what leaves it.

Each source sends a 1000-byte packet every 1.75 s (4571 bit/s), which is exactly
the rate of the link. Flow 0 runs alone from 0 s and has the link to itself.
Flow 1 starts at 10 s, and from then on twice as much is offered as the link can
send. While both have packets waiting, flow 1 gets two thirds of the link: in
the output, about three of its packets leave for every one or two of flow 0.
Both sources stop at 50 s, and the queues drain by about 91 s.

The plot (drr.png) shows arrivals above and departures below.

    uv run python examples/drr.py
"""

import matplotlib.pyplot as plt
import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.sink import PacketSink
from ns.scheduler.drr import DRRServer
from ns.utils.splitter import Splitter


def packet_arrival():
    """Seconds between two packets of one source."""
    return 1.75


def const_size():
    """Bytes in each packet."""
    return 1000.0


env = simpy.Environment()

# The sources differ in their flow ID and in when they start (seconds).
pg1 = DistPacketGenerator(
    env, "flow_0", packet_arrival, const_size, initial_delay=0.0, finish=50, flow_id=0
)
pg2 = DistPacketGenerator(
    env, "flow_1", packet_arrival, const_size, initial_delay=10.0, finish=50, flow_id=1
)

# One sink after the server, and one per flow before it.
ps = PacketSink(env)
sink_1 = PacketSink(env)
sink_2 = PacketSink(env)

# The link is as fast as one source (bit/s). The list gives the weights of flows
# 0 and 1: DRR adds 1500 and 3000 bytes of credit to them in each round, and a
# flow sends packets while its credit covers them.
source_rate = 8.0 * const_size() / packet_arrival()
drr_server = DRRServer(env, source_rate, [1, 2], debug=True)
splitter_1 = Splitter()
splitter_2 = Splitter()

# Wiring: source, splitter, then the server (and a sink for the record).
pg1.out = splitter_1
pg2.out = splitter_2

splitter_1.out1 = drr_server
splitter_1.out2 = sink_1
splitter_2.out1 = drr_server
splitter_2.out2 = sink_2

drr_server.out = ps

env.run(until=100)

# Departure times in seconds, filed under the flow ID.
print("At the packet sink, packet arrival times for flow 0 are:")
print(ps.arrivals[0])

print("At the packet sink, packet arrival times for flow 1 are:")
print(ps.arrivals[1])

# Two time axes, one below the other, with a line for every packet.
fig, (ax1, ax2) = plt.subplots(nrows=2, ncols=1, sharex=True)
ax1.vlines(sink_1.arrivals[0], 0.0, 1.0, colors="g", linewidth=2.0, label="Flow 0")
ax1.vlines(sink_2.arrivals[1], 0.0, 0.7, colors="r", linewidth=2.0, label="Flow 1")
ax1.set_title("Arrival times at DRR switch")
ax1.set_ylim([0, 1.5])
ax1.set_xlim([0, max(ps.arrivals[0]) + 10])
ax1.grid(True)
ax1.legend()

ax2.vlines(ps.arrivals[0], 0.0, 1.0, colors="g", linewidth=2.0, label="Flow 0")
ax2.vlines(ps.arrivals[1], 0.0, 0.7, colors="r", linewidth=2.0, label="Flow 1")
ax2.set_title("Departure times from DRR switch")
ax2.set_xlabel("time")
ax2.set_ylim([0, 1.5])
ax2.set_xlim([0, max(ps.arrivals[0]) + 10])
ax2.grid(True)
ax2.legend()

fig.savefig("drr.png")

plt.show()
