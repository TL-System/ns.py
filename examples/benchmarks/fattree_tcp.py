r"""A larger workload for timing the simulator: TCP CUBIC flows in a k=4 fat tree.

    core              0   1             2   3
                       \ /               \ /
    aggregation         4                 5
                        | \             / |
                        |   \         /   |
                        |     \     /     |
                        |       \ /       |
                        |       / \       |
                        |     /     \     |
                        |   /         \   |
                        | /             \ |
    edge                6                 7
                       / \               / \
    host             20   21           22   23

This is pod 0 with the core switches; the numbers are node IDs. The other three
pods look the same and hang from the same core switches. In all there are 20
switches and 16 hosts.

Ten flows join random pairs of hosts. Each application writes 1024 bytes every
0.8 ms (about 10 Mbit/s) for 10 s over links of 100 Mbit/s. Unlike fattree.py,
this script wires the switches itself, and uses a FIFO queue on every port. The
hosts are switches too: each sends from and receives at its port 0.

It prints nothing and takes several seconds. Time it with

    time uv run python examples/benchmarks/fattree_tcp.py
"""

from functools import partial

import simpy

from ns.flow.cubic import TCPCubic
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.switch.switch import SimplePacketSwitch
from ns.topos.fattree import build as build_fattree
from ns.topos.utils import generate_fib, generate_flows

env = simpy.Environment()

# The parameters. `finish_time` is in seconds and `buffer_size` in packets.
n_flows = 10
finish_time = 10
k = 4
pir = 100000000  # 100 Mbps
buffer_size = 1000


def size_dist():
    """Bytes in each write of the application."""
    return 1024


def arrival_dist():
    """Seconds between two writes."""
    return 0.0008  # 10 Mbps


# The topology, and random flows between its hosts.
ft = build_fattree(k)

hosts = set()
for n in ft.nodes():
    if ft.nodes[n]["type"] == "host":
        hosts.add(n)

all_flows = generate_flows(
    ft,
    hosts,
    n_flows,
    finish_time=finish_time,
    arrival_dist=arrival_dist,
    size_dist=size_dist,
)

# A TCP sender and a receiver for every flow.
for fid in all_flows:
    pg = TCPPacketGenerator(env, all_flows[fid], cc=TCPCubic(), element_id=fid, debug=False)
    ps = TCPSink(env)

    all_flows[fid].pkt_gen = pg
    all_flows[fid].pkt_sink = ps

# Forwarding tables along every path, and back again for the ACKs, which have
# the flow ID plus 10000.
ft = generate_fib(ft, all_flows, tcp=True)

# Only the commented-out fair switch below uses these scheduling classes.
n_classes_per_port = 4
weights = {c: 1 for c in range(n_classes_per_port)}


def flow_to_classes(packet, n_id=0, fib=None):
    assert fib is not None
    return (packet.flow_id + n_id + fib[packet.flow_id]) % n_classes_per_port


# One switch per node, holding its forwarding table.
for node_id in ft.nodes():
    node = ft.nodes[node_id]
    flow_classes = partial(flow_to_classes, n_id=node_id, fib=node["flow_to_port"])

    # node["device"] = FairPacketSwitch(
    #     env, k, pir, buffer_size, weights, "DRR", flow_classes, element_id=f"{node_id}"
    # )
    node["device"] = SimplePacketSwitch(env, k, pir, buffer_size, element_id=f"{node_id}")
    node["device"].demux.fib = node["flow_to_port"]

# The links: each output port leads to the switch of its neighbor.
for n in ft.nodes():
    node = ft.nodes[n]
    for port_number, next_hop in node["port_to_nexthop"].items():
        node["device"].ports[port_number].out = ft.nodes[next_hop]["device"]


# Attach the endpoints. `demux.ends` names where a flow ID leaves the network:
# data at the receiver, ACKs at the sender.
for flow_id, flow in all_flows.items():
    flow.pkt_gen.out = ft.nodes[flow.src]["device"]
    ft.nodes[flow.dst]["device"].demux.ends[flow_id] = flow.pkt_sink

    flow.pkt_sink.out = ft.nodes[flow.dst]["device"]
    ft.nodes[flow.src]["device"].demux.ends[flow_id + 10000] = flow.pkt_gen


env.run(until=100)

# Uncomment to look at the results of five flows (with `from random import sample`).
# for flow_id in sample(sorted(all_flows.keys()), 5):
#     print(f"Flow {flow_id}")
#     print(all_flows[flow_id].pkt_sink.waits)
#     print(all_flows[flow_id].pkt_sink.arrivals)
#     print(all_flows[flow_id].pkt_sink.perhop_times)
