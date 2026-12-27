"""Compare packet traces and rank completion times with Days scalar."""

import json
from pathlib import Path
from typing import cast

import networkx as nx
import pytest
import simpy

from ns.collectives import (
    Message,
    all_to_all,
    double_tree_all_reduce,
    expert_all_to_all,
    halving_doubling_all_reduce,
    ring_all_gather,
    ring_all_reduce,
    ring_broadcast,
    ring_reduce_scatter,
    send_recv,
)
from ns.collectives.runner import Collective
from ns.flow.cc import TCPReno
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.topos.network import Network
from ns.utils.recorder import Recorder
from ns.utils.schedule import seconds, to_ns
from scripts.days_reference import FIXTURES
from tests.topos.test_days_network import check_trace, observe_path


@pytest.mark.parametrize(
    "name,messages",
    [
        ("ring_allreduce", ring_all_reduce(3, 1501)),
        ("allgather", ring_all_gather(3, 1501)),
        ("reduce_scatter", ring_reduce_scatter(3, 1501)),
        ("all_to_all", all_to_all(3, 1500)),
        ("seeded_all_to_all", expert_all_to_all(3, 400, 7, tokens=2, skew="uniform")),
        ("send_recv", send_recv(2, 1250)),
        ("double_tree", double_tree_all_reduce(4, 1001)),
        ("halving_doubling", halving_doubling_all_reduce(4, 2000)),
        ("broadcast", ring_broadcast(3, 1250, root=1)),
    ],
)
def test_days_collective(tmp_path: Path, name: str, messages: list[Message]) -> None:
    reference = json.loads((FIXTURES / f"{name}.json").read_text())
    hosts = reference["scenario"]["hosts"]
    n = len(hosts)
    graph = nx.Graph()
    graph.add_nodes_from(hosts, type="host")
    graph.add_nodes_from(range(n, 2 * n + 1), type="switch")
    for h in hosts:
        graph.add_edges_from([(h, h + n), (h + n, 2 * n)])
    env = simpy.Environment()
    net = Network(env, graph, rate=8e9, delay=seconds(100), waiting_limit=32)
    # Later messages install their taps mid-run. Split out the wires now.
    for link in net.ports:
        _ = net.wires[link]
    rec = Recorder(env)
    starts = {}

    def pair(flow: Flow, src: Host, dst: Host) -> tuple[TCPPacketGenerator, TCPSink]:
        starts[flow.fid] = to_ns(env.now)
        path = cast(list[int], flow.path)
        forward = observe_path(net, rec, flow.fid, path)
        reverse = observe_path(net, rec, flow.fid, path[::-1], feedback=True)
        sender = TCPPacketGenerator(env, flow, TCPReno(mss=1000, cwnd=2000), host=src)
        sink = TCPSink(env, host=dst)
        sender.out = rec.source(src.tx, route=forward, kind="tcp_data")
        sink.out = rec.source(dst.tx, route=reverse, kind="tcp_ack")
        return sender, sink

    run = Collective(net, messages, hosts, tcp=pair, compute=seconds(1))
    env.run()
    check_trace(rec, tmp_path, name)
    observed = reference["observed"]
    assert starts == {s["flow_id"]: s["start_ns"] for s in observed["stages"]}
    # Days starts each end marker at the last local ACK or inbound delivery.
    ends = [0] * n
    for m in messages:
        ack, arrival = run.acked[m.id].value, run.received[m.id].value
        assert ack is not None and arrival is not None
        ends[m.src] = max(ends[m.src], to_ns(ack))
        ends[m.dst] = max(ends[m.dst], to_ns(arrival))
    assert ends == observed["completion_ns"]
    assert to_ns(run.completion_time) == max(ends)
