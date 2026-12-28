"""Tail drop and Random Early Detection (RED) buffers in front of WFQ, side by side.

    splitter_1 --out1--> tail_drop_buffer_1 --+
                                              +--> wfq_server_1 --> tail_drop_sink
    splitter_2 --out1--> tail_drop_buffer_2 --+

    splitter_1 --out2--> red_buffer_1 --------+
                                              +--> wfq_server_2 --> red_sink
    splitter_2 --out2--> red_buffer_2 --------+

pg1 (flow 0) feeds splitter_1 and pg2 (flow 1) feeds splitter_2, so both halves
receive exactly the same traffic. A packet keeps its place in its flow's buffer
(8 packets) until the WFQ server has sent it (`zero_downstream_buffer` on the
buffer, `zero_buffer` on the server).

Each source sends 100 packets of 1000 bytes, one a second (8000 bit/s). The WFQ
server also sends 8000 bit/s, half of what the two flows offer, and its equal
weights give each flow one packet every 2 s, so the buffers grow.

Both halves lose about the same number of packets, 43 to 45 of each flow, because
the link is the same. The delays differ. Tail drop drops only when a buffer is
full, so the buffer stays full and the delay settles at 15 s. RED drops at random
once the average queue exceeds `min_threshold` = 2 packets, so the queue stays
shorter, and most packets are delayed by 6 to 12 s.

RED uses the average of the queue, not its length at the moment. By default the
average moves only 1/512 of the way to each new sample, which is too slow for a
run of 100 packets. `weight_factor=2` makes it move 1/4 of the way.

    uv run python examples/red_wfq.py
"""

import random

import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.sink import PacketSink
from ns.port.port import Port
from ns.port.red_port import REDPort
from ns.scheduler.wfq import WFQServer
from ns.utils.splitter import Splitter


def packet_arrival():
    """Constant packet arrival at one per second."""
    return 1


def packet_size():
    """Constant packet size of 1000 bytes."""
    return 1000


# RED draws random numbers. The seed makes every run print the same.
random.seed(1)

env = simpy.Environment()

# Two sources, both sending from 0 to 100 seconds.
pg1 = DistPacketGenerator(
    env, "flow_1", packet_arrival, packet_size, initial_delay=0.0, finish=100, flow_id=0
)
pg2 = DistPacketGenerator(
    env, "flow_2", packet_arrival, packet_size, initial_delay=0.0, finish=100, flow_id=1
)

# One sink for each half.
tail_drop_sink = PacketSink(env)
red_sink = PacketSink(env)

source_rate = 8.0 * packet_size() / packet_arrival()

# The RED buffers, one per flow. The thresholds and the limit are in packets,
# and `max_probability` is the drop probability just below `max_threshold`.
red_buffer_1 = REDPort(
    env,
    source_rate,
    qlimit=8,
    max_threshold=6,
    min_threshold=2,
    max_probability=0.8,
    weight_factor=2,
    zero_downstream_buffer=True,
)
red_buffer_2 = REDPort(
    env,
    source_rate,
    qlimit=8,
    max_threshold=6,
    min_threshold=2,
    max_probability=0.8,
    weight_factor=2,
    zero_downstream_buffer=True,
)

# The tail drop buffers have the same rate and size. Then a WFQ server for each
# half, with equal weights for the two flows, and the two splitters.
tail_drop_buffer_1 = Port(env, source_rate, qlimit=8, zero_downstream_buffer=True)
tail_drop_buffer_2 = Port(env, source_rate, qlimit=8, zero_downstream_buffer=True)
wfq_server_1 = WFQServer(env, source_rate, [0.5 * source_rate, 0.5 * source_rate], zero_buffer=True)
wfq_server_2 = WFQServer(env, source_rate, [0.5 * source_rate, 0.5 * source_rate], zero_buffer=True)
splitter_1 = Splitter()
splitter_2 = Splitter()

# Each splitter copies its flow into both halves.
pg1.out = splitter_1
pg2.out = splitter_2

# The tail drop half.
splitter_1.out1 = tail_drop_buffer_1
tail_drop_buffer_1.out = wfq_server_1
splitter_2.out1 = tail_drop_buffer_2
tail_drop_buffer_2.out = wfq_server_1
wfq_server_1.out = tail_drop_sink

# The RED half.
splitter_1.out2 = red_buffer_1
red_buffer_1.out = wfq_server_2
splitter_2.out2 = red_buffer_2
red_buffer_2.out = wfq_server_2
wfq_server_2.out = red_sink

# All packets are gone long before 10000 seconds.
env.run(until=10000)

# Drops are counted by each buffer, delays (seconds) by each sink.
print("The number of packets dropped in tail drop upstream buffers:")
print(f"Flow 0: {tail_drop_buffer_1.packets_dropped}")
print(f"Flow 1: {tail_drop_buffer_2.packets_dropped}")

print("Statistics for packets passing through tail drop upstream buffers: ")

for flow_id in tail_drop_sink.waits:
    print(f"Packet delays in flow {flow_id}: {tail_drop_sink.waits[flow_id]}")
    print(
        f"The number of packets received in flow {flow_id}: {tail_drop_sink.packets_received[flow_id]}"
    )
    print(
        f"The number of bytes received in flow {flow_id}: {tail_drop_sink.bytes_received[flow_id]}"
    )
    print(
        f"The absolute packet arrival times in flow {flow_id}: {tail_drop_sink.arrivals[flow_id]}"
    )

print("The number of packets dropped in RED upstream buffers:")
print(f"Flow 0: {red_buffer_1.packets_dropped}")
print(f"Flow 1: {red_buffer_2.packets_dropped}")

print("Statistics for packets passing through RED upstream buffers: ")
for flow_id in red_sink.waits:
    print(f"Packet delays in flow {flow_id}: {red_sink.waits[flow_id]}")
    print(f"The number of packets received in flow {flow_id}: {red_sink.packets_received[flow_id]}")
    print(f"The number of bytes received in flow {flow_id}: {red_sink.bytes_received[flow_id]}")
    print(f"The absolute packet arrival times in flow {flow_id}: {red_sink.arrivals[flow_id]}")
