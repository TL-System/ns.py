"""Replay Days scalar packet traces through real switches."""

from itertools import pairwise
from pathlib import Path

import networkx as nx
import simpy

from ns.demux.fib_demux import FIBDemux
from ns.flow.cc import TCPReno
from ns.flow.dcqcn import DCQCN
from ns.flow.flow import Flow
from ns.packet.dcqcn_source import DCQCNSink, DCQCNSource
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.scheduler.ecn import ECNRamp
from ns.topos import fattree, rail, routing
from ns.topos.network import Network
from ns.utils.recorder import Recorder
from scripts.days_reference import FIXTURES, PACKET_FILES


def observe_path(
    net: Network,
    rec: Recorder,
    fid: int,
    path: list[int],
    *,
    feedback: bool = False,
) -> list[int]:
    """Tap both sides of each wire without replacing the forwarding decision."""
    links = [net.ports[edge].origin.number for edge in pairwise(path)]
    # Days records the next egress as the target, even on a shared input.
    targets = links[1:] + [net.hosts[path[-1]].origin.number]
    for edge, link, target in zip(pairwise(path), links, targets, strict=True):
        tx, wire = net.ports[edge], net.wires[edge]
        end = "feedback" if feedback else "delivered"
        before = rec.departure(tx.out, link=link, source=link, target=target)
        after = rec.arrival(
            wire.out,
            link=link,
            node=target,
            disposition=end if edge[1] == path[-1] else None,
        )
        tx.out = FIBDemux(ends={fid: before}, default=tx.out)
        wire.out = FIBDemux(ends={fid: after}, default=wire.out)
    return links


def check_trace(rec: Recorder, tmp_path: Path, name: str) -> None:
    rec.write(tmp_path)
    for file in PACKET_FILES:
        expected = FIXTURES / name / file
        assert (tmp_path / file).read_bytes() == expected.read_bytes()


def test_days_fat_tree_ecmp(tmp_path: Path) -> None:
    env = simpy.Environment()
    rec = Recorder(env)
    graph = fattree.build(4)
    graph.remove_nodes_from(range(21, 36, 2))  # One host per edge in this run.
    net = Network(env, graph, rate=8e9, delay=100e-9, waiting_limit=32)
    src, dst = 20, 32
    left, right = net.hosts[src], net.hosts[dst]
    paths = routing.all_shortest_paths(graph, src, dst)
    for fid, start in enumerate([0, 10e-6]):
        key = routing.fat_tree_flow_hash(
            left.origin.number,
            right.origin.number,
            seed=7,
            transport="reno",
            initial_delay=start,
            packet_size=1000,
            size=2000,
        )
        path = routing.fat_tree_ecmp(paths, key)
        net.route(fid, path)
        forward = observe_path(net, rec, fid, path)
        reverse = observe_path(net, rec, fid, path[::-1], feedback=True)
        stream = Flow(fid, src, dst, size=2000, start_time=start)
        cc = TCPReno(mss=1000, cwnd=2000)
        sender = TCPPacketGenerator(env, stream, cc, host=left)
        right.receivers[fid] = sink = TCPSink(env, host=right)
        sender.out = rec.source(left.tx, route=forward, kind="tcp_data")
        sink.out = rec.source(right.tx, route=reverse, kind="tcp_ack")

    env.run()
    check_trace(rec, tmp_path, "ecmp_fat_tree")


def test_days_rail_ecmp(tmp_path: Path) -> None:
    """The first message crosses spine 9, the second spine 8. Both replies use 8."""
    env = simpy.Environment()
    rec = Recorder(env)
    graph = rail.build(gpus=4, gpus_per_server=2, nics_per_asw=2, psws=2)

    # NICs run at 8 Gbit/s. The links between switches run twice as fast.
    for _, _, edge in graph.edges(data=True):
        if edge["type"] == "rail_spine":
            edge["rate"] = 16e9
    net = Network(env, graph, rate=8e9, delay=100e-9, waiting_limit=32)
    router = rail.ECMP(graph)

    # Reuse the router so the second message gets the next source port.
    left, right = net.hosts[1], net.hosts[2]
    for fid, start in enumerate([0, 10e-6]):
        path, reply = router.routes(1, 2)
        net.route(fid, path, reply)
        forward = observe_path(net, rec, fid, path)
        reverse = observe_path(net, rec, fid, reply, feedback=True)

        stream = Flow(fid, 1, 2, size=2000, start_time=start)
        cc = TCPReno(mss=1000, cwnd=2000)
        sender = TCPPacketGenerator(env, stream, cc, host=left)
        right.receivers[fid] = sink = TCPSink(env, host=right)
        sender.out = rec.source(left.tx, route=forward, kind="tcp_data")
        sink.out = rec.source(right.tx, route=reverse, kind="tcp_ack")

    env.run()
    check_trace(rec, tmp_path, "ecmp_rail")


def test_days_dcqcn_notifications_retrace_the_data_path(tmp_path: Path) -> None:
    env = simpy.Environment()
    rec = Recorder(env)
    graph = nx.path_graph(4)
    graph.add_nodes_from([0, 3], type="host")
    graph.add_nodes_from([1, 2], type="switch")
    graph[1][2]["rate"] = 4e9
    ramp = ECNRamp(2000, 2000, 1, 16_000, seed=7)
    net = Network(env, graph, rate=8e9, delay=100e-9, ecn=ramp, waiting_limit=32)
    path = [0, 1, 2, 3]
    net.route(0, path)
    forward = observe_path(net, rec, 0, path)
    reverse = observe_path(net, rec, 0, path[::-1], feedback=True)
    cc = DCQCN(
        8e9,
        min_rate=10**9,
        g=0.25,
        ai_rate=125_000_000,
        hai_rate=500_000_000,
        alpha_resume_interval_ns=2000,
        rate_decrease_interval_ns=2000,
        rp_timer_ns=2000,
    )
    sink = DCQCNSink(env, host=net.hosts[3], cnp_interval=8e-6)
    sender = DCQCNSource(
        env,
        Flow(0, 0, 3, size=16_000),
        cc,
        host=net.hosts[0],
        mtu=1000,
        sink=sink,
    )
    sender.out = rec.source(net.hosts[0].tx, route=forward)
    sink.out = rec.source(net.hosts[3].tx, route=reverse)
    env.run(until=100e-6)
    assert sink.bytes_received[0] == 16_000
    assert sender.cnps_received == sink.cnps_sent == 4
    check_trace(rec, tmp_path, "dcqcn")
