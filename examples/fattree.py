r"""Send ten flows through a k=4 fat tree with DRR on every link.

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

Each flow joins two hosts picked at random, along one of the shortest paths
between them. It sends 1024 bytes every 0.8 ms (about 10 Mbit/s) for 10 s. The
links run at 1 Gbit/s, so even all ten flows on one link would use only a tenth
of it. The script prints nothing: it ends with a check that every flow's packets
all arrived.

    uv run python examples/fattree.py
"""

from functools import partial

import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.scheduler.drr import DRRServer
from ns.topos.fattree import build
from ns.topos.network import Network
from ns.topos.utils import generate_flows

env = simpy.Environment()

# The topology, then the parameters: rate in bit/s, buffers in packets, and one
# DRR weight for each of ten classes.
ft = build(4)
n_flows, rate, buffer_size = 10, 1e9, 1000
weights = [1] * n_flows

# `Network` creates a device for every node and a link each way for every edge.
net = Network(env, ft, rate, buffer_size=buffer_size, server="DRR", weights=weights)


def flow_class(offset: int, packet: Packet) -> int:
    """Rotate the class numbers by node and port to break simultaneous ties."""
    assert isinstance(packet.flow_id, int)
    return (packet.flow_id + offset) % n_flows


# Use DRR in place of each host's transmit queue. Keep the graph's neighbor
# order for both scheduling classes and the labels in PacketSink.perhop_times.
senders = {}
for u in ft:
    for i, v in enumerate(ft[u]):
        # A host gets a new DRR server, feeding its wire, behind a buffer of its
        # own. A switch already has one for this link.
        if u in net.hosts:
            port = DRRServer(env, rate, weights, origin=net.hosts[u].origin)
            port.out = net.wires[u, v]
            senders[u] = port.set_buffer(buffer_size, f"{u}_{i}")
        else:
            port = net.ports[u, v]
            output = net.switches[u].egress_ports[net.port_numbers[u, v]]
            output.element_id = f"{u}_{i}"
        assert isinstance(port, DRRServer)
        port.flow_classes = partial(flow_class, u + i)

# Ten random flows. Each is routed, given a source at one end and a sink at the
# other.
all_flows = generate_flows(ft, net.hosts, n_flows)
for fid, flow in all_flows.items():
    assert flow.path is not None
    net.route(fid, flow.path)
    source = DistPacketGenerator(
        env,
        f"Flow_{fid}",
        lambda: 0.0008,
        lambda: 1024,
        finish=10,
        flow_id=fid,
    )
    source.out = senders[flow.src]
    flow.pkt_gen = source
    flow.pkt_sink = net.hosts[flow.dst].receivers[fid] = PacketSink(env)

# The sources stop at 10 s, so every queue has drained by 1000 s.
env.run(until=1000)
for fid, flow in all_flows.items():
    assert flow.pkt_sink.packets_received[fid] == flow.pkt_gen.packets_sent
