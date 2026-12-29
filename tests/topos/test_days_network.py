"""Replay Days scalar packet traces through real switches."""

from collections.abc import Hashable, Sequence
from itertools import count, pairwise
from pathlib import Path
from typing import Any

import networkx as nx
import pytest
import simpy

from ns.demux.fib_demux import FIBDemux
from ns.flow.cc import TCPReno
from ns.flow.dcqcn import DCQCN
from ns.flow.flow import Flow
from ns.packet.constant import ConstantSource
from ns.packet.dcqcn_source import DCQCNSink, DCQCNSource
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.scheduler.ecn import ECNRamp
from ns.topos import fattree, rail, routing
from ns.topos.network import Network
from ns.utils.recorder import Recorder, Tap
from scripts.days_reference import FIXTURES, PACKET_FILES


def observe_path(
    net: Network,
    rec: Recorder,
    fid: int,
    path: Sequence[Hashable],
    *,
    feedback: bool = False,
    egress_links: list[int] | None = None,
) -> list[int]:
    """Tap both sides of each wire without replacing the forwarding decision."""
    ports = [net.ports[edge].origin.number for edge in pairwise(path)]
    # An NVLink notification has a link number but shares the sending host's port.
    links = ports if egress_links is None else [egress_links[p] for p in ports]
    # Days records the next egress as the target, even on a shared input.
    targets = ports[1:] + [net.hosts[path[-1]].origin.number]
    for edge, source, link, target in zip(pairwise(path), ports, links, targets, strict=True):
        tx, wire = net.ports[edge], net.wires[edge]
        end = "feedback" if feedback else "delivered"
        before = rec.departure(tx.out, link=link, source=source, target=target)
        after = rec.arrival(
            wire.out,
            link=link,
            node=target,
            disposition=end if edge[1] == path[-1] else None,
        )
        tx.out = FIBDemux(ends={fid: before}, default=tx.out)
        wire.out = FIBDemux(ends={fid: after}, default=wire.out)
    return links


def observe_spray(
    net: Network,
    rec: Recorder,
    fid: int,
    paths: list[list[int]],
    key: int,
    mode: str,
    seed: int,
    *,
    entropy_count: int | None = None,
    kind: str | None = None,
    card: bool = False,
    reply: bool = False,
) -> Tap:
    """Predict the route at the source and check it against the real switches."""
    if reply:
        # Keep the data path numbers even if the reverse paths sort differently.
        paths = [path[::-1] for path in paths]
    src, dst = paths[0][0], paths[0][-1]
    routes = [[net.ports[edge].origin.number for edge in pairwise(path)] for path in paths]

    # At the host predict the route in entropy order. The switch still has
    # to choose the right path, including when several values share a route.
    choices = routes
    if not reply and mode in ("ecmp", "feedback"):
        assert entropy_count is not None
        path_of = routing.entropy_paths(paths, net.switches, key, seed)
        choices = [routes[path_of(value)] for value in range(entropy_count)]
        if mode == "ecmp":
            mode = "permute"

    # Days counts sends at the host, even when the packet has to wait there.
    # A RoCE frame is already on the card when it is built.
    source = rec.source(None if card else net.hosts[src].tx, route=[], kind=kind)
    sends = count()
    pending: dict[int, list[int]] = {}

    def enqueue(packet: Packet) -> Any:
        result = source.put(packet)
        assert packet.uid is not None
        pending[packet.uid] = routing.spray(choices, key, next(sends), mode, seed)
        return result

    def tap(edge: tuple[int, int]) -> None:
        tx, wire = net.ports[edge], net.wires[edge]
        link = tx.origin.number
        before, after = tx.out, wire.out

        # The next output is the target in both CSVs. At the last link the
        # target is the destination host itself.
        def target(packet: Packet) -> int:
            assert packet.uid is not None
            row = rec.packets[packet.uid]
            assert row.route[row.hop] == link
            if edge[1] == dst:
                return net.hosts[dst].origin.number
            return row.route[row.hop + 1]

        def depart(packet: Packet) -> Any:
            # Days leaves the route empty until the first departure.
            if edge[0] == src:
                assert packet.uid is not None
                if reply:
                    assert packet.spray_index is not None
                    rec.packets[packet.uid].route = routes[packet.spray_index]
                elif mode == "feedback":
                    # The host has already committed to an entropy value.
                    # Check the actual path against that value at every hop.
                    assert packet.spray_value is not None
                    rec.packets[packet.uid].route = choices[packet.spray_value]
                else:
                    rec.packets[packet.uid].route = pending.pop(packet.uid)
            return rec.departure(before, link=link, source=link, target=target(packet)).put(packet)

        def arrive(packet: Packet) -> Any:
            end = None
            if edge[1] == dst:
                end = "feedback" if reply else "delivered"
            result = rec.arrival(after, link=link, node=target(packet), disposition=end).put(packet)

            # Check the choice even if the first output dropped this packet.
            assert packet.uid is not None and packet.spray_index is not None
            assert routes[packet.spray_index] == rec.packets[packet.uid].route
            return result

        tx.out = FIBDemux(ends={fid: Tap(depart)}, default=before)
        wire.out = FIBDemux(ends={fid: Tap(arrive)}, default=after)

    # Shared links see the packet once, whichever path the switch chose.
    for edge in {edge for path in paths for edge in pairwise(path)}:
        tap(edge)
    return source if reply or mode == "feedback" else Tap(enqueue)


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


@pytest.mark.parametrize("mode", ["random", "permute"])
def test_days_spray(tmp_path: Path, mode: str) -> None:
    """Eight sends through a k=4 fat tree with one host per edge switch."""
    env = simpy.Environment()
    rec = Recorder(env)
    graph = fattree.build(4)
    graph.remove_nodes_from(range(21, 36, 2))
    net = Network(env, graph, rate=8e9, delay=100e-9, waiting_limit=32)

    # The two references have the same traffic and hence the same flow key.
    paths = routing.all_shortest_paths(graph, 20, 32)
    key = 7044965913799401231
    net.spray(0, paths, mode=mode, seed=7, flow_key=key)
    net.hosts[32].receivers[0] = PacketSink(env)
    source = ConstantSource(net.hosts[20], 1000, 1e-6, size=8000)
    source.out = observe_spray(net, rec, 0, paths, key, mode, 7)

    env.run()
    check_trace(rec, tmp_path, f"spray_{mode}")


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
