"""Run the seeded chain and fat-tree workloads with SimPy.

Count events in a separate run so instrumentation doesn't affect wall times.
Packets are delivered data packets. Hops count link traversals in both
directions, including TCP ACKs. The chain uses one port with propagation delay.
"""

from collections.abc import Callable
import random
from time import perf_counter

import simpy

from ns.flow.cubic import TCPCubic
from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.sink import PacketSink
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.port.port import Port
from ns.switch.switch import FairPacketSwitch, SimplePacketSwitch
from ns.topos.fattree import build
from ns.topos.utils import generate_fib, generate_flows


class CountingEnvironment(simpy.Environment):
    steps = 0

    def step(self) -> None:
        self.steps += 1
        super().step()


def chain(env: simpy.Environment, finish: float) -> Callable[[], tuple[int, int]]:
    source = DistPacketGenerator(env, "g", lambda: 1e-4, lambda: 1000, finish=finish)
    port = Port(env, 1e8, qlimit=100, delay=1e-3)
    sink = PacketSink(env)
    source.out, port.out = port, sink
    return lambda: (
        sink.packets_received[0],
        port.packets_received - port.packets_dropped,
    )


def fattree(
    env: simpy.Environment, kind: str, finish: float
) -> Callable[[], tuple[int, int]]:
    tree = build(4)
    hosts = {n for n in tree if tree.nodes[n]["type"] == "host"}
    tcp = kind == "tcp"
    flows = generate_flows(
        tree,
        hosts,
        10,
        finish_time=finish,
        arrival_dist=lambda: 0.0008,
        size_dist=lambda: 1024,
    )
    for fid, flow in flows.items():
        if tcp:
            flow.pkt_gen = TCPPacketGenerator(env, flow, TCPCubic(), element_id=fid)
            flow.pkt_sink = TCPSink(env)
        else:
            flow.pkt_gen = DistPacketGenerator(
                env,
                f"F{fid}",
                lambda: 0.0008,
                lambda: 1024,
                finish=finish,
                flow_id=fid,
            )
            flow.pkt_sink = PacketSink(env)

    generate_fib(tree, flows, tcp=tcp)
    for n in tree:
        node = tree.nodes[n]
        if kind == "drr":
            node["device"] = FairPacketSwitch(
                env, 4, 1e9, 1000, dict.fromkeys(flows, 1), "DRR", element_id=str(n)
            )
        else:
            node["device"] = SimplePacketSwitch(
                env, 4, 1e8 if tcp else 1e9, 1000, element_id=str(n)
            )
        node["device"].demux.fib = node["flow_to_port"]
    for n in tree:
        node = tree.nodes[n]
        for port, neighbor in node["port_to_nexthop"].items():
            node["device"].ports[port].out = tree.nodes[neighbor]["device"]
    for fid, flow in flows.items():
        src = tree.nodes[flow.src]["device"]
        dst = tree.nodes[flow.dst]["device"]
        flow.pkt_gen.out = src
        dst.demux.ends[fid] = flow.pkt_sink
        if tcp:
            flow.pkt_sink.out = dst
            src.demux.ends[fid + 10000] = flow.pkt_gen

    def counts() -> tuple[int, int]:
        packets = sum(f.pkt_sink.packets_received[i] for i, f in flows.items())
        hops = sum(
            port.packets_received
            for n in tree
            for port in tree.nodes[n]["device"].ports
        )
        return packets, hops

    return counts


def run(env: simpy.Environment, kind: str, finish: float) -> tuple[int, int, float]:
    random.seed(1)
    counts = chain(env, finish) if kind == "chain" else fattree(env, kind, finish)
    start = perf_counter()
    env.run(until=finish + 5)
    elapsed = perf_counter() - start
    packets, hops = counts()
    return packets, hops, elapsed


def benchmark(kind: str, finish: float) -> None:
    env = CountingEnvironment()
    packets, hops, _ = run(env, kind, finish)
    best = min(run(simpy.Environment(), kind, finish)[2] for _ in range(3))
    print(
        f"{kind:5} events={env.steps} packets={packets} hops={hops} "
        f"events/packet={env.steps / packets:.2f} events/hop={env.steps / hops:.2f} "
        f"best of 3={best:.3f}s",
        flush=True,
    )


if __name__ == "__main__":
    for kind, finish in [("chain", 1.0), ("udp", 1.0), ("drr", 1.0), ("tcp", 2.0)]:
        benchmark(kind, finish)
