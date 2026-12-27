"""The M/M/1 queue: random arrivals and random sizes at one FIFO port.

    pg --> port (1000 bit/s) --> ps
            ^
            pm (samples the queue)

Packets arrive as a Poisson process, with exponential gaps, at λ = 0.5 packets/s.
Their sizes are exponential with a mean of 100 bytes, so sending one takes 0.8 s
on average and the service rate is μ = 1.25 packets/s. The link is busy for the
fraction ρ = λ/μ = 0.4 of the time. With no limit on the queue in practice, this
is the textbook M/M/1 queue, which predicts:

- mean time in the system (waiting and being sent): 1 / (μ - λ) = 1.33 s.
  This is the "average wait" that the run prints.
- mean number of packets in the system: ρ / (1 - ρ) = 0.67.
  This is the "average system occupancy".

The runs are random, so the results only come close to the theory. Nothing is
dropped.

Three histograms are saved:

- WaitHistogram.png: the times in the system, which are exponential.
- QueueHistogram.png: the number of packets in the system. Each bar is about
  ρ = 0.4 times as high as the one before.
- ArrivalHistogram.png: the gaps between arrivals at the sink. They are
  exponential with a mean of 2 s, like the gaps between arrivals at the port
  (Burke's theorem).

    uv run python examples/mm1.py
"""

import random
from functools import partial

import matplotlib.pyplot as plt
import numpy as np
import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.sink import PacketSink
from ns.port.monitor import PortMonitor
from ns.port.port import Port

# `partial` turns a function with a parameter into one with none. `expovariate`
# takes a rate, so its mean is one over the argument.
arrival_dist = partial(random.expovariate, 0.5)
size_dist = partial(random.expovariate, 0.01)  # a mean size of 100 bytes
samp_dist = partial(random.expovariate, 1.0)  # the monitor looks about once a second
port_rate = 1000.0  # bits/s

env = simpy.Environment()

# The sink prints nothing, as there are thousands of packets. The port holds up
# to 10000 packets, far more than this load ever queues.
ps = PacketSink(env, debug=False, rec_arrivals=True)
pg = DistPacketGenerator(env, "pg", arrival_dist, size_dist, flow_id=0)
port = Port(env, port_rate, qlimit=10000)

# The monitor counts the packets in the port, with the one being sent.
pm = PortMonitor(env, port, samp_dist, pkt_in_service_included=True)

# Wire packet generators, switch ports, and sinks together
pg.out = port
port.out = ps

# 8000 seconds give about 4000 packets.
env.run(until=8000)

# Records are filed under the flow ID, 0.
print("Last 10 waits: " + ", ".join([f"{x:.3f}" for x in ps.waits[0][-10:]]))
print(f"Last 10 queue sizes: {pm.sizes[-10:]}")
print("Last 10 sink arrival times: " + ", ".join([f"{x:.3f}" for x in ps.arrivals[0][-10:]]))
print(f"average wait = {sum(ps.waits[0]) / len(ps.waits[0]):.3f}")
print(f"received: {port.packets_received}, dropped {port.packets_dropped}, sent {pg.packets_sent}")
print(f"loss rate: {float(port.packets_dropped) / port.packets_received}")
print(f"average system occupancy: {float(sum(pm.sizes)) / len(pm.sizes):.3f}")

# The plots. `density=True` scales each one so that its bars cover an area of 1.
fig, axis = plt.subplots()
axis.hist(ps.waits[0], bins=100, density=True)
axis.set_title("Histogram of times in the system")
axis.set_xlabel("time (s)")
axis.set_ylabel("normalized frequency of occurrence")
fig.savefig("WaitHistogram.png")
plt.show()
fig, axis = plt.subplots()
axis.hist(pm.sizes, bins=range(max(pm.sizes) + 2), align="left", density=True)
axis.set_title("Histogram of the number of packets in the system")
axis.set_xlabel("packets")
axis.set_ylabel("normalized frequency of occurrence")
fig.savefig("QueueHistogram.png")
plt.show()
fig, axis = plt.subplots()
axis.hist(np.diff(ps.arrivals[0]), bins=100, density=True)
axis.set_title("Histogram of the gaps between arrivals at the sink")
axis.set_xlabel("time (s)")
axis.set_ylabel("normalized frequency of occurrence")
fig.savefig("ArrivalHistogram.png")
plt.show()
