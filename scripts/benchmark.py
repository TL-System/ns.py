"""Run the seeded chain and fat-tree workloads with SimPy.

The script measures how much work the simulator does and how long it takes, so
that a change to the code can be judged for speed. For each of four workloads it
prints the number of SimPy events, events per delivered packet and per hop, and
the best wall-clock time of three runs:

    uv run --locked python scripts/benchmark.py

The workloads are "chain" (source, port, wire, sink), and three on a k=4 fat tree:
"udp" (constant sources, FIFO switches), "drr" (the same with DRR switches) and
"tcp" (TCP CUBIC flows). "Seeded" means that the random choices are the same in
every run.

Count events in a separate run so instrumentation doesn't affect wall times.
Packets are delivered data packets. Hops count link traversals in both
directions, including TCP ACKs. The chain connects a port to a wire.
"""

import random
from collections.abc import Callable
from time import perf_counter

import simpy

from ns.flow.cubic import TCPCubic
from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.sink import PacketSink
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.port.port import Port
from ns.port.wire import Wire
from ns.scheduler.ecn import ECNRamp
from ns.switch.switch import FairPacketSwitch, SimplePacketSwitch
from ns.topos.fattree import build
from ns.topos.utils import generate_fib, generate_flows


class CountingEnvironment(simpy.Environment):
    """An environment that counts the events SimPy processes."""

    # SimPy calls `step` once for each event.
    steps = 0

    def step(self) -> None:
        self.steps += 1
        super().step()


def chain(env: simpy.Environment, finish: float) -> Callable[[], tuple[int, int]]:
    """Build source, port, wire and sink, with traffic until `finish` seconds.

    Returns a function that reads (packets delivered, hops) after the run.
    """

    # A packet of 1000 bytes every 0.1 ms is 80 Mbit/s, on a 100 Mbit/s link
    # with 1 ms of propagation delay.
    source = DistPacketGenerator(env, "g", lambda: 1e-4, lambda: 1000, finish=finish)
    port = Port(env, 1e8, qlimit=100)
    wire = Wire(env, 1e-3, origin=port.origin)
    sink = PacketSink(env)
    source.out, port.out, wire.out = port, wire, sink
    return lambda: (
        sink.packets_received[0],
        port.packets_received - port.packets_dropped,
    )


def fattree(
    env: simpy.Environment, kind: str, finish: float, *, delay: float = 0, separate: bool = False
) -> Callable[[], tuple[int, int]]:
    """Build a k=4 fat tree with ten flows of kind udp, drr, wfq, ecn or tcp.

    A positive `delay` adds a wire to each link. Use `separate=True` with
    the same delay to give each wire entry its own event. By default these
    hand-wired switches connect directly. Returns a function like `chain` does.
    """

    # Ten flows between random hosts, each on one of its shortest paths.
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

    # A source and a sink for each flow: 1024 bytes every 0.8 ms.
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

    # Forwarding tables for all flows, then a four-port switch on every node,
    # hosts included (a host uses only one of its ports). DRR and WFQ give every flow
    # the same weight. The TCP workload runs on 100 Mbit/s links, the others on
    # 1 Gbit/s links.
    generate_fib(tree, flows, tcp=tcp)
    for n in tree:
        node = tree.nodes[n]
        if kind in ("drr", "wfq"):
            node["device"] = FairPacketSwitch(
                env, 4, 1e9, 1000, dict.fromkeys(flows, 1), kind.upper(), element_id=str(n)
            )
        else:
            ecn = ECNRamp(2048, 8192, 1, 1_000_000) if kind == "ecn" else None
            node["device"] = SimplePacketSwitch(
                env, 4, 1e8 if tcp else 1e9, 1000, element_id=str(n), ecn=ecn
            )
        node["device"].demux.fib = node["flow_to_port"]

    # Connect each port to the switch of the neighbor it leads to.
    for n in tree:
        node = tree.nodes[n]
        for port, neighbor in node["port_to_nexthop"].items():
            sender = node["device"].ports[port]
            receiver = tree.nodes[neighbor]["device"]
            if delay:
                sender.out = wire = Wire(
                    env, (lambda: delay) if separate else delay, origin=sender.origin
                )
                wire.out = receiver
            else:
                sender.out = receiver

    # Attach the ends of each flow to the switches of its two hosts. ACKs of a
    # TCP flow return under its flow ID plus 10000.
    for fid, flow in flows.items():
        src = tree.nodes[flow.src]["device"]
        dst = tree.nodes[flow.dst]["device"]
        flow.pkt_gen.out = src
        dst.demux.ends[fid] = flow.pkt_sink
        if tcp:
            flow.pkt_sink.out = dst
            src.demux.ends[fid + 10000] = flow.pkt_gen

    def counts() -> tuple[int, int]:
        # Every arrival at an output port is one link traversal.
        packets = sum(f.pkt_sink.packets_received[i] for i, f in flows.items())
        hops = sum(port.packets_received for n in tree for port in tree.nodes[n]["device"].ports)
        return packets, hops

    return counts


def run(env: simpy.Environment, kind: str, finish: float) -> tuple[int, int, float]:
    """Run one workload and return (packets, hops, wall-clock seconds)."""

    # The same flows and paths in every run.
    random.seed(1)
    counts = chain(env, finish) if kind == "chain" else fattree(env, kind, finish)

    # Time only the simulation, not the set-up. The sources stop at `finish`, and
    # five more simulated seconds let the queued packets arrive.
    start = perf_counter()
    env.run(until=finish + 5)
    elapsed = perf_counter() - start
    packets, hops = counts()
    return packets, hops, elapsed


def benchmark(kind: str, finish: float) -> None:
    """Print one line of results for a workload."""

    # One run that counts events, then three timed runs without the counter. The
    # fastest one is the least disturbed by other work on the machine.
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
    # Each workload and the simulated seconds during which its sources send.
    for kind, finish in [("chain", 1.0), ("udp", 1.0), ("drr", 1.0), ("tcp", 2.0)]:
        benchmark(kind, finish)
