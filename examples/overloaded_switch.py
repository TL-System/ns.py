"""A source sends faster than the output port can, so the port drops packets.

    pg --> port (200 bit/s) --> ps

A 100-byte packet arrives every 1.5 s, which is 800 bits / 1.5 s = 533 bit/s.
The port sends only 200 bit/s, or one packet every 4 s. Its buffer holds 300
bytes: the packet being sent and two that wait. A packet that finds it full is
dropped ("tail drop").

By the time the run stops at 20 s, the source has sent 14 packets. The sink has
received 4 of them, 7 were dropped, and 3 are still in the port. The delays are
4, 6.5, 9 and 11.5 s. They grow while the buffer fills, but never beyond 12 s,
the time to send three packets.

    uv run python examples/overloaded_switch.py
"""

import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.sink import PacketSink
from ns.port.port import Port


def packet_arrival():
    """Seconds between two packets."""
    return 1.5


def packet_size():
    """Bytes in each packet."""
    return 100.0


env = simpy.Environment()

# The sink prints every arrival. The port has a rate in bits/s, and
# `limit_bytes=True` makes `qlimit` count bytes rather than packets.
ps = PacketSink(env, debug=True)
pg = DistPacketGenerator(env, "pg", packet_arrival, packet_size, flow_id=0)
port = Port(env, rate=200.0, qlimit=300, limit_bytes=True)

# Source, port, sink.
pg.out = port
port.out = ps

# Calling `env.run` again with a later time would resume the simulation.
env.run(until=20)

# The sink files its records under the flow ID, which is 0.
print(f"waits: {ps.waits[0]}")
print(f"received: {ps.packets_received[0]}, dropped {port.packets_dropped}, sent {pg.packets_sent}")
