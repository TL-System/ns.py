"""Replay the Days scalar fat-tree ECMP reference through real switches."""

from itertools import pairwise
from pathlib import Path

import simpy

from ns.demux.fib_demux import FIBDemux
from ns.flow.cc import TCPReno
from ns.flow.flow import Flow
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.topos import fattree, routing
from ns.topos.network import Network
from ns.utils.recorder import Recorder
from scripts.days_reference import FIXTURES, PACKET_FILES


def observe_path(
    net: Network, rec: Recorder, fid: int, path: list[int], *, feedback: bool = False,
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
            wire.out, link=link, node=target,
            disposition=end if edge[1] == path[-1] else None,
        )
        tx.out = FIBDemux(ends={fid: before}, default=tx.out)
        wire.out = FIBDemux(ends={fid: after}, default=wire.out)
    return links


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
            left.origin.number, right.origin.number, seed=7, transport="reno",
            initial_delay=start, packet_size=1000, size=2000,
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
    rec.write(tmp_path)
    for name in PACKET_FILES:
        expected = FIXTURES / "ecmp_fat_tree" / name
        assert (tmp_path / name).read_bytes() == expected.read_bytes()
