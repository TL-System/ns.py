"""The Virtual Clock scheduler, and how it holds back a flow that used an idle link.

    pg1 (flow 0) --> splitter_1 --out1--+
                         |              |
                        out2            +--> vc_server --> ps
                         v              |        ^
                      sink_1            |     monitor
    pg2 (flow 1) --> splitter_2 --out1--+
                         |
                        out2
                         v
                      sink_2

Each flow has a "vtick", the time that its virtual clock advances for each bit:
the inverse of the rate reserved for it. A packet is stamped with its flow's
clock, and the smallest stamp is sent first. The vticks [2, 1] reserve twice as
much for flow 1 as for flow 0. The stamps of flow 0 step by 16000 s per packet
and those of flow 1 by 8000 s, so real time hardly matters here.

Each source sends 1000 bytes every 1.75 s, almost as fast as the 4600 bit/s
link. Flow 0 is alone until 10 s, and its clock runs far ahead. So when flow 1
starts, it gets the whole link for 13 packets in a row, until its stamps catch
up. After that it gets two packets for each one of flow 0. The monitor's samples
show the queue of flow 0 growing meanwhile. Sampling times are random.

The plot (virtual_clock.png) shows arrivals above and departures below.

    uv run python examples/virtual_clock.py
"""

from functools import partial
from random import expovariate

import matplotlib.pyplot as plt
import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.sink import PacketSink
from ns.scheduler.monitor import ServerMonitor
from ns.scheduler.virtual_clock import VirtualClockServer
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

# The link rate in bit/s, and the vtick of flows 0 and 1 in seconds per bit.
source_rate = 4600.0
vc_server = VirtualClockServer(env, source_rate, [2, 1], debug=True)

# The monitor samples the queue of every flow about every 10 seconds, counting
# the packet being sent.
monitor = ServerMonitor(env, vc_server, partial(expovariate, 0.1), pkt_in_service_included=True)
splitter_1 = Splitter()
splitter_2 = Splitter()

# Wiring: source, splitter, then the server (and a sink for the record).
pg1.out = splitter_1
pg2.out = splitter_2

splitter_1.out1 = vc_server
splitter_1.out2 = sink_1
splitter_2.out1 = vc_server
splitter_2.out2 = sink_2

vc_server.out = ps

# The queues are empty long before 1000 seconds.
env.run(until=1000)

# The samples of the monitor, then the departure times, filed under the flow ID.
print("At the Virtual Clock server, the queue lengths in # packets for flow 0 are:")
print(monitor.sizes[0])
print("At the Virtual Clock server, the queue lengths in # packets for flow 1 are:")
print(monitor.sizes[1])
print("At the Virtual Clock server, the queue lengths in bytes for flow 0 are:")
print(monitor.byte_sizes[0])
print("At the Virtual Clock server, the queue lengths in bytes for flow 1 are:")
print(monitor.byte_sizes[1])

print("At the packet sink, packet arrival times for flow 0 are:")
print(ps.arrivals[0])

print("At the packet sink, packet arrival times for flow 1 are:")
print(ps.arrivals[1])

# Two time axes, one below the other, with a line for every packet.
fig, (ax1, ax2) = plt.subplots(nrows=2, ncols=1, sharex=True)
ax1.vlines(sink_1.arrivals[0], 0.0, 1.0, colors="g", linewidth=2.0, label="Flow 0")
ax1.vlines(sink_2.arrivals[1], 0.0, 0.7, colors="r", linewidth=2.0, label="Flow 1")
ax1.set_title("Arrival times at the VC server")
ax1.set_ylim([0, 1.5])
ax1.set_xlim([0, max(sink_1.arrivals[0]) + 10])
ax1.grid(True)
ax1.legend()

ax2.vlines(ps.arrivals[0], 0.0, 1.0, colors="g", linewidth=2.0, label="Flow 0")
ax2.vlines(ps.arrivals[1], 0.0, 0.7, colors="r", linewidth=2.0, label="Flow 1")
ax2.set_title("Departure times from the VC server")
ax2.set_xlabel("time")
ax2.set_ylim([0, 1.5])
ax2.set_xlim([0, max(ps.arrivals[0]) + 10])
ax2.grid(True)
ax2.legend()

fig.savefig("virtual_clock.png")

plt.show()
