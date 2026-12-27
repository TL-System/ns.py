"""Tail drop at a DRR switch whose buffer holds barely one packet.

    pg1 (flow 0) --+
                   +--> switch (one output, port 0) --> ps
    pg2 (flow 1) --+

Each source sends three 1000-byte packets, one a second. flow 1 is 0.1 s behind
flow 0. The port sends 1000.0125 bytes/s, so a packet of flow 0 takes just
under 1 s, and the buffer holds 1100 bytes, counting the packet being sent.

So every packet of flow 1 arrives while a packet of flow 0 is still being sent,
and 2000 bytes would not fit: all three are dropped. All three of flow 0 arrive.
The DRR weights [1, 2] have no effect, since the two flows are never queued
together.

The port rate is a little over 8000 bit/s on purpose. Each transmission ends
just before the next packet of flow 0 arrives. At exactly 8000 bit/s the two
would fall in the same nanosecond, the departing packet would still count, and
flow 0 would lose packets too.

    uv run python examples/fair_packet_switch.py
"""

import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.sink import PacketSink
from ns.switch.switch import FairPacketSwitch


def packet_arrival():
    """Constant packet arrival interval."""
    return 1.0


def const_size():
    """Constant packet size in bytes."""
    return 1000.0


env = simpy.Environment()

# `rec_flow` makes each source record when it creates its packets.
pg1 = DistPacketGenerator(
    env,
    "flow_0",
    packet_arrival,
    const_size,
    initial_delay=0.0,
    finish=3,
    flow_id=0,
    rec_flow=True,
)
pg2 = DistPacketGenerator(
    env,
    "flow_1",
    packet_arrival,
    const_size,
    initial_delay=0.1,
    finish=3,
    flow_id=1,
    rec_flow=True,
)
ps = PacketSink(env)

port_rate = 8000.1  # in bits/s
buffer_size = 1100  # in bytes


# A switch with one output, scheduled by DRR.
switch = FairPacketSwitch(
    env,
    nports=1,
    port_rate=port_rate,
    buffer_size=buffer_size,
    weights=[1, 2],
    server="DRR",
    debug=True,
)

# Count the buffer in bytes rather than packets.
switch.egress_ports[0].limit_bytes = True

# Both sources feed the switch. Its forwarding table sends flows 0 and 1 to
# output port 0, which leads to the sink.
pg1.out = switch
pg2.out = switch
switch.demux.fib = {0: 0, 1: 0}
switch.ports[0].out = ps

# Run until no events are left.
env.run()

print("\n==========Basic Info==========")

print(
    f"The buffer size is {buffer_size} bytes, the port rate is {port_rate / 8} bytes/sec, "
    f"and the packet size is {const_size()} bytes."
)

print("==========Result==========")
print("For the switch, the packet arrival times for flow 0 are:")
print(pg1.time_rec)

print("For the switch, the packet arrival times for flow 1 are:")
print(pg2.time_rec)

print("At the packet sink, packet arrival times for flow 0 are:")
print(ps.arrivals[0])

print("At the packet sink, packet arrival times for flow 1 are:")
print(ps.arrivals[1])
