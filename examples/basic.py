"""Two packet sources, each with its own wire, feed one packet sink.

    pg1 (flow_1) --> wire1 --+
                             +--> ps
    pg2 (flow_2) --> wire2 --+

A wire only delays packets. It has no rate and no queue, so a packet of any size
needs just the propagation delay to cross it. In the output, the delays of
flow_2 are all 0.10 s, because wire2 has a fixed delay. Those of flow_1 scatter
around 0.1 s, because wire1 draws a random delay for every packet. The random
numbers are not seeded, so flow_1 differs from run to run.

    uv run python examples/basic.py
"""

import random
from functools import partial
from random import expovariate

import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.sink import PacketSink
from ns.port.wire import Wire


def arrival_1():
    """Packets arrive with a constant interval of 1.5 seconds."""
    return 1.5


def arrival_2():
    """Packets arrive with a constant interval of 2.0 seconds."""
    return 2.0


def delay_dist():
    """The fixed propagation delay of wire2, in seconds."""
    return 0.1


def packet_size():
    """Exponentially distributed sizes in bytes, with a mean of about 100."""
    return int(expovariate(0.01))


env = simpy.Environment()

# The devices. With `rec_flow_ids=False`, the sink files its records under the
# name of the source ("flow_1") rather than under the numeric flow ID.
ps = PacketSink(env, rec_flow_ids=False, debug=True)

pg1 = DistPacketGenerator(env, "flow_1", arrival_1, packet_size, flow_id=0)
pg2 = DistPacketGenerator(env, "flow_2", arrival_2, packet_size, flow_id=1)

# wire1 has a Gaussian delay (mean 0.1 s, standard deviation 0.02 s). A wire
# never reorders, so a fast packet cannot overtake the one ahead of it.
wire1 = Wire(env, partial(random.gauss, 0.1, 0.02), wire_id=1, debug=True)
wire2 = Wire(env, delay_dist, wire_id=2, debug=True)

# Wiring: each element hands its packets to the element in `out`.
pg1.out = wire1
pg2.out = wire2
wire1.out = ps
wire2.out = ps

# Simulate 100 seconds: 67 packets leave pg1 and 50 leave pg2.
env.run(until=100)

# A delay is measured from the moment the source creates the packet. The debug
# messages above call the two flows 0 and 1, after their flow IDs.
print("Flow 1 packet delays: " + ", ".join([f"{x:.2f}" for x in ps.waits["flow_1"]]))
print("Flow 2 packet delays: " + ", ".join([f"{x:.2f}" for x in ps.waits["flow_2"]]))

print("Packet arrival times in flow 1: " + ", ".join([f"{x:.2f}" for x in ps.arrivals["flow_1"]]))

print("Packet arrival times in flow 2: " + ", ".join([f"{x:.2f}" for x in ps.arrivals["flow_2"]]))
