"""Compare arrivals with numeric and callable propagation delays on every link."""

from random import Random
from typing import Any

import pytest
import simpy

from ns.flow.cc import TCPReno
from ns.flow.flow import Flow
from ns.flow.hpcc import HPCC
from ns.packet.constant import ConstantSource
from ns.packet.packet import Packet
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.packet.sink import PacketSink
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.scheduler.credit import Credit
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.pfc import PFC
from ns.topos import fattree, leaf_spine, rail
from ns.topos.network import Network
from ns.topos.routing import all_shortest_paths, shortest_path
from ns.utils.recorder import Tap
from ns.utils.schedule import seconds

SERVERS = ["FIFO", "DRR", "WFQ", "WRR", "SP"]


def trace(seed: int, callable_delay: bool) -> list[tuple]:
    """Send three kinds of traffic into a shared, slower last hop."""
    rng = Random(seed)
    env = simpy.Environment()
    if seed % 3 == 0:
        graph = fattree.build(4)
    elif seed % 3 == 1:
        graph = leaf_spine.build(3, 2, 2)
    else:
        graph = rail.build(8, 2, 2, 2)

    # Different path delays can reorder the packets of the sprayed flow.
    for _, _, edge in graph.edges(data=True):
        edge["delay"] = seconds(rng.choice([7, 100, 500, 1000]))
    hosts = [u for u in graph if graph.nodes[u]["type"] == "host"]
    a, b, c, dst = rng.sample(hosts, 4)
    (last,) = graph[dst]
    graph[last][dst]["rate"] = 2e9

    control = seed // 15
    net = Network(
        env,
        graph,
        8e9,
        server=SERVERS[seed % len(SERVERS)],
        weights=[rng.randint(1, 4) for _ in range(3)],
        buffer_size=3 if control == 0 else None,
        ecn=ECNRamp(500, 1500, 0.5, 100000, seed),
        pfc=PFC(1000, 500, 32000, host_links=True) if control == 1 else None,
        credit=Credit(12, 100, coalesce_units=4) if control == 2 else None,
        telemetry=True,
    )
    records: list[tuple] = []

    def observe(link: int, out: Any) -> Tap:
        def put(packet: Packet) -> object:
            # Record both sides of admission, including any new congestion mark.
            before = (env.now, link, packet.uid, packet.current_time, packet.ce, packet.hops)
            result = out.put(packet)
            records.append((*before, packet.ce, packet.perhop_time.copy(), result is None))
            return result

        return Tap(put)

    # Observe at the receiving end so the sender can still book ahead.
    for wire in net.wires.values():
        if callable_delay:
            delay = seconds(wire.fixed_ns)
            wire.delay_dist = lambda d=delay: d
        wire.out = observe(wire.origin.number, wire.out)

    net.spray(0, all_shortest_paths(graph, a, dst), seed=seed)
    net.route(1, shortest_path(graph, b, dst))
    net.route(2, shortest_path(graph, c, dst))
    target = net.hosts[dst]
    target.receivers[0] = data = PacketSink(env)
    ConstantSource(net.hosts[a], 500, seconds(200), size=6000, flow_id=0, dst=dst)

    target.receivers[1] = tcp = TCPSink(env, host=target)
    reno = TCPReno(mss=500, cwnd=1500)
    source = TCPPacketGenerator(env, Flow(1, b, dst, size=6000), reno, host=net.hosts[b])

    sink = RoCESink(env, host=target, size=6000)
    cc = HPCC(10000, 8e9)
    card = RoCEPacketGenerator(
        env, Flow(2, c, dst, size=6000), host=net.hosts[c], mtu=500, rto=50e-6, sink=sink, cc=cc
    )
    env.run(until=seconds(200000))

    records.append((data.bytes_received[0], tcp.bytes_delivered, source.last_ack, reno.cwnd))
    records.append((sink.bytes_delivered, card.snd_una, card.retransmissions, cc.cwnd, card.rate))
    for switch in net.switches.values():
        for queue in switch.egress_ports:
            records.append(
                (queue.packets_received, queue.packets_dropped, queue.packet_count, queue.byte_size)
            )
    return records


@pytest.mark.parametrize("seed", range(45))
def test_bookings_match_ordinary_wire_entries(seed: int) -> None:
    # Each discipline sees all three topologies, with drops, PFC and credits.
    assert trace(seed, callable_delay=False) == trace(seed, callable_delay=True)
