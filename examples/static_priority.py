"""A static priority (SP) server always sends the more important flow first.

    pg1 (flow_1, priority 1) --+
                               +--> sp1 (8000 bit/s) --> ps
    pg2 (flow_2, priority 2) --+

The packets are 1000 bytes, so each takes 1 s to send. flow_1 sends one every
1.5 s and flow_2 one every 2 s, together 9333 bit/s: more than the link's
8000 bit/s. A larger number means a higher priority, so a packet of flow_2 is
next whenever one is waiting. It is never interrupted, and it never interrupts.

In the output, flow_2 gets everything it asks for (10 packets delivered in 20 s,
of 10 sent), and flow_1 gets what is left: every other second (9 packets
delivered, of 14 sent). Its queue grows.

The debug messages number packets per source, and name the classes after the
flow IDs: class 0 is flow_1 and class 1 is flow_2.

    uv run python examples/static_priority.py
"""

import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.sink import PacketSink
from ns.scheduler.sp import SPServer


def arrival_1():
    """Packets arrive with a constant interval of 1.5 seconds."""
    return 1.5


def arrival_2():
    """Packets arrive with a constant interval of 2.0 seconds."""
    return 2.0


def packet_size():
    """Bytes in each packet."""
    return 1000


env = simpy.Environment()

# The server: 8000 bit/s, and a priority for each flow ID.
sp1 = SPServer(env, 8000, {0: 1, 1: 2}, debug=True)
ps = PacketSink(env, debug=True)

pg1 = DistPacketGenerator(env, "flow_1", arrival_1, packet_size, flow_id=0)
pg2 = DistPacketGenerator(env, "flow_2", arrival_2, packet_size, flow_id=1)

# Both sources feed the one server, which feeds the sink.
pg1.out = sp1
pg2.out = sp1
sp1.out = ps

# The debug messages are the output of this example.
env.run(until=20)
