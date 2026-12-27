"""Two levels of Weighted Fair Queueing (WFQ) servers: flows form groups, groups
share a link.

    grp_0_flow_0 --> port --+
    grp_0_flow_1 --> port --+--> server of group 0 --+
    grp_0_flow_2 --> port --+                        |
                                                     +--> drr_server --> ps
    grp_1_flow_0 --> port --+                        |
    grp_1_flow_1 --> port --+--> server of group 1 --+
    grp_1_flow_2 --> port --+

Each flow has a `Port` of rate zero and no limit in front of its group's server.
It takes no time and drops nothing. It is the buffer in which a packet keeps its
place while the two levels of schedulers choose it (`zero_downstream_buffer` on
the sending side, `zero_buffer` on the receiving side). Flow IDs such as
"grp_1_flow_2" combine the group and the flow within it, so that they are unique
across the whole network. The variables named `drr_server` hold WFQ servers here.

All weights are 1, at both levels. The top server classifies by flow too, so it
shares its link equally among the six flows, not between the two groups.

Every flow sends a 1000-byte packet at 0, 1 and 2 s. A group link (48000 bit/s)
needs 1/6 s per packet and the top link (96000 bit/s) 1/12 s, so each round is
over after 2/3 s, long before the next one begins. No flow is ever short of
capacity, and the weights only settle the order within a round: at the sink,
flow 0 of each group arrives first (0.25 and 0.33 s), then flow 1, then flow 2.

    uv run python examples/two_level_wfq.py
"""

import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.sink import PacketSink
from ns.port.port import Port
from ns.scheduler.wfq import WFQServer


def packet_arrival():
    """Seconds between two packets of one flow."""
    return 1


def const_size():
    """Bytes in each packet."""
    return 1000.0


env = simpy.Environment()

# Rates in bit/s. Each link is twice as fast as all the flows that use it.
total_groups = 2
total_flows_per_group = 3
source_rate = 8.0 * const_size() / packet_arrival()
service_rate_L1 = 2 * total_groups * total_flows_per_group * source_rate
service_rate_L2 = 2 * total_flows_per_group * source_rate

# One weight per flow ID for the top server.
group_weights = {}
drr_server_per_group = {}

for grp_id in range(total_groups):
    for flow_id in range(total_flows_per_group):
        group_weights[f"grp_{grp_id}_flow_{flow_id}"] = 1

# The top server first, as the group servers will be connected to it.
ps = PacketSink(env)
drr_server = WFQServer(env, service_rate_L1, group_weights, zero_buffer=True)
drr_server.out = ps

# Then one server for each group, with the flows that belong to it.
for grp_id in range(total_groups):
    flow_weights = {}
    for flow_id in range(total_flows_per_group):
        flow_weights[f"grp_{grp_id}_flow_{flow_id}"] = 1

    drr_server_per_group[f"grp_{grp_id}"] = WFQServer(
        env,
        service_rate_L2,
        flow_weights,
        zero_buffer=True,
        zero_downstream_buffer=True,
    )

    for flow_id in range(total_flows_per_group):
        pg = DistPacketGenerator(
            env,
            f"grp_{grp_id}_flow_{flow_id}",
            packet_arrival,
            const_size,
            initial_delay=0.0,
            finish=3,
            flow_id=f"grp_{grp_id}_flow_{flow_id}",
        )

        # Source, buffer port, group server.
        tail_drop_buffer = Port(env, 0, qlimit=None, zero_downstream_buffer=True, debug=True)

        pg.out = tail_drop_buffer
        tail_drop_buffer.out = drr_server_per_group[f"grp_{grp_id}"]

    # Every group server feeds the top server.
    drr_server_per_group[f"grp_{grp_id}"].out = drr_server

# The sources stop at 3 s, and the run ends long after the last departure.
env.run(until=100)

# The times in seconds at which each flow's packets reach the sink.
for grp_id in range(total_groups):
    for flow_id in range(total_flows_per_group):
        print(
            f"At the packet sink, packet arrival times for group {grp_id} and flow {flow_id} are:"
        )
        print(ps.arrivals[f"grp_{grp_id}_flow_{flow_id}"])
