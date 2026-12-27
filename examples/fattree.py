"""Send ten flows through a k=4 fat tree with DRR on every link."""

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
ft = build(4)
n_flows, rate, buffer_size = 10, 1e9, 1000
weights = [1] * n_flows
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

env.run(until=1000)
for fid, flow in all_flows.items():
    assert flow.pkt_sink.packets_received[fid] == flow.pkt_gen.packets_sent
