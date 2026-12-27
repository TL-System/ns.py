"""Intra-server delivery, including Days' separate send and receive instants."""

import csv
import json
from itertools import pairwise
from math import inf, nan
from pathlib import Path
from typing import cast

import networkx as nx
import pytest
import simpy

from ns.collectives import (
    Message,
    all_to_all,
    expert_all_to_all,
    hierarchical_all_reduce,
    nvls_all_reduce,
    ring_all_gather,
    ring_all_reduce,
    ring_broadcast,
    ring_reduce_scatter,
    send_recv,
)
from ns.collectives.nvlink import NVLink
from ns.collectives.runner import Collective
from ns.demux.fib_demux import FIBDemux
from ns.flow.cc import TCPReno
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.topos import rail
from ns.topos.network import Network
from ns.utils.recorder import Recorder
from ns.utils.schedule import seconds, to_ns
from scripts.days_reference import FIXTURES
from tests.topos.test_days_network import check_trace


@pytest.mark.parametrize(
    "name,messages",
    [
        ("nvlink", send_recv(2, 2000)),
        ("nvls", nvls_all_reduce(3, 1024, head=1, reduce=37e-9)),
        ("hierarchical", hierarchical_all_reduce(4, 2000, 2)),
    ],
)
def test_days_nvlink(tmp_path: Path, name: str, messages: list[Message]) -> None:
    reference = json.loads((FIXTURES / f"{name}.json").read_text())
    spec = reference["scenario"]["topology"]["spectrum_x"]
    n = spec["gpus"]
    graph = rail.build(n, spec["gpus_per_server"], spec["nics_per_asw"], spec["psws"])
    for a, b, kind in graph.edges(data="type"):
        if kind == "rail_spine":
            graph[a][b]["rate"] = spec["uplink_rate_bps"]
    env = simpy.Environment()
    net = Network(env, graph, rate=8e9, delay=100e-9, waiting_limit=32)
    rec = Recorder(env)
    # In Days a notification adds a link ID but no logical process.
    links = [node["egress_link"] for node in reference["logical_processes"]]
    for edge in net.ports:
        _ = net.wires[edge]

    def observe(fid: int, path: list[int], feedback: bool) -> list[int]:
        ports = [net.ports[e].origin.number for e in pairwise(path)]
        targets = ports[1:] + [net.hosts[path[-1]].origin.number]
        for edge, src, dst in zip(pairwise(path), ports, targets, strict=True):
            tx, wire = net.ports[edge], net.wires[edge]
            end = "feedback" if feedback else "delivered"
            before = rec.departure(tx.out, link=links[src], source=src, target=dst)
            after = rec.arrival(
                wire.out,
                link=links[src],
                node=dst,
                disposition=end if edge[1] == path[-1] else None,
            )
            tx.out = FIBDemux(ends={fid: before}, default=tx.out)
            wire.out = FIBDemux(ends={fid: after}, default=wire.out)
        return [links[port] for port in ports]

    def pair(flow: Flow, src: Host, dst: Host) -> tuple[TCPPacketGenerator, TCPSink]:
        path = cast(list[int], flow.path)
        sender = TCPPacketGenerator(env, flow, TCPReno(mss=1000, cwnd=2000), host=src)
        sink = TCPSink(env, host=dst)
        forward = observe(flow.fid, path, False)
        reverse = observe(flow.fid, path[::-1], True)
        sender.out = rec.source(src.tx, route=forward, kind="tcp_data")
        sink.out = rec.source(dst.tx, route=reverse, kind="tcp_ack")
        return sender, sink

    run = Collective(net, messages, range(n), tcp=pair, compute=1e-9, nvlink=NVLink(32e9, 25e-9))
    env.run(until=run.done)
    check_trace(rec, tmp_path, name)
    with (FIXTURES / "nvlink_times.csv").open() as file:
        records = [r for r in csv.DictReader(file) if r["case"] == name]
    # NVLS reserves a flow ID for each head timer, absent from the messages.
    ids = sorted(int(r["flow_id"]) for r in records)
    assert [ids[i] for i in run.started] == [int(r["flow_id"]) for r in records]
    ends = [0] * n
    for m, row in zip(messages, sorted(records, key=lambda r: int(r["flow_id"])), strict=True):
        send, receive = run.acked[m.id].value, run.received[m.id].value
        assert send is not None and receive is not None
        assert to_ns(run.started[m.id]) == int(row["start_ns"])
        assert to_ns(send) == int(row["send_ns"])
        assert to_ns(receive) == int(row["receive_ns"])
        ends[m.src] = max(ends[m.src], to_ns(send))
        ends[m.dst] = max(ends[m.dst], to_ns(receive))
    assert ends == reference["observed"]["completion_ns"]
    assert env.now == run.completion_time == seconds(max(ends))


def test_only_the_network_path_creates_endpoints() -> None:
    graph = rail.build(4, 2, 2, 1)
    env = simpy.Environment()
    net = Network(env, graph, 8e9, delay=10e-9)
    nvlink = NVLink(32e9, 25e-9)
    local = Collective(net, send_recv(2, 1250), [1, 0], nvlink=nvlink)
    env.run(until=local.acked[0])
    assert env.now == seconds(1) and not local.done.triggered
    env.run(until=local.done)
    assert env.now == seconds(613)
    assert not net.hosts[1].senders and not net.hosts[0].receivers
    # Reuse the flow ID. No route was installed, even for the reply.
    network = Collective(net, send_recv(2, 1250), [1, 0])
    env.run(until=network.done)
    assert 0 in net.hosts[1].senders and 0 in net.hosts[0].receivers


def test_nvlink_uses_each_networks_own_graph() -> None:
    env = simpy.Environment()
    nvlink = NVLink(32e9, 25e-9)
    messages = send_recv(2, 1000)

    # The same two host labels share a server only on the first fabric.
    shared = rail.build(2, gpus_per_server=2, nics_per_asw=2, psws=1)
    separate = rail.build(2, gpus_per_server=1, nics_per_asw=2, psws=1)
    first = Network(env, shared, 8e9)
    second = Network(env, separate, 8e9)
    assert first.graph is shared
    assert second.graph is separate

    local = Collective(first, messages, [0, 1], nvlink=nvlink)
    remote = Collective(second, messages, [0, 1], nvlink=nvlink)
    env.run()

    assert local.completion_time == seconds(550)
    assert remote.completion_time == seconds(2080)
    assert not first.hosts[0].senders
    assert 0 in second.hosts[0].senders


def test_local_timer_needs_no_path_and_rounds_each_hop_up() -> None:
    graph = nx.Graph()
    graph.add_nodes_from(["left", "right"], type="host", server="shared")
    graph.add_nodes_from(["a", "b"], type="switch")
    graph.add_edges_from([("left", "a"), ("right", "b")])
    env = simpy.Environment(initial_time=seconds(103))
    run = Collective(
        Network(env, graph, 8e9),
        send_recv(2, 1),
        ["right", "left"],
        nvlink=NVLink(25e9, 1e-9),
    )
    env.run(until=run.done)
    # At 25 Gb/s each one-byte hop rounds from 0.32 ns to 1 ns.
    assert run.acked[0].value == seconds(104)
    assert run.received[0].value == run.completion_time == seconds(107)


@pytest.mark.parametrize("roce,end", [(False, 5462), (True, 5557)])
def test_mixed_all_to_all(roce: bool, end: int) -> None:
    # Days all_to_all with 4,004 bytes on two servers and one spine.
    graph = rail.build(4, 2, 2, 1)
    for a, b, kind in graph.edges(data="type"):
        if kind == "rail_spine":
            graph[a][b]["rate"] = 16e9
    env = simpy.Environment()
    net = Network(env, graph, 8e9, delay=100e-9)
    rec = Recorder(env)
    net.hosts[1].out = rec.source(net.hosts[1].out, route=[])

    def pair(flow: Flow, src: Host, dst: Host) -> tuple[RoCEPacketGenerator, RoCESink]:
        sink = RoCESink(env, host=dst, size=1001)
        sender = RoCEPacketGenerator(env, flow, host=src, mtu=1000, rto=1e-4, sink=sink)
        return sender, sink

    run = Collective(
        net,
        all_to_all(4, 4004),
        range(4),
        compute=1e-9,
        nvlink=NVLink(32e9, 25e-9),
        roce=pair if roce else None,
    )
    env.run(until=run.done)
    # Rank 0 has one local peer. The two network peers never share its NVLink.
    assert run.received[0].value == seconds(552)
    assert set(net.hosts[0].senders) == {1, 2}
    # On rank 1, the notify timer takes its ID after both opening TCP windows.
    # RoCE reserves its pacing IDs first and builds frames at transmission.
    assert list(rec.packets)[:4] == ([49, 61, 73, 85] if roce else [13, 25, 37, 49])
    assert run.completion_time == seconds(end)


def test_tied_broadcasts_open_one_tcp_window_at_a_time() -> None:
    """Two NVLink arrivals release two TCP sends on GPU 1 at 552 ns."""
    env = simpy.Environment()
    net = Network(env, rail.build(4, 2, 2, 1), 8e9, delay=100e-9)
    nvlink = NVLink(32e9, 25e-9)
    rec = Recorder(env)
    relay = net.hosts[1]
    relay.out = rec.source(relay.out, route=[])

    # Each broadcast goes 0 -> 1 locally and 1 -> 2 through the network.
    runs = [
        Collective(
            net, ring_broadcast(3, 1001), [0, 1, 2], first_flow=fid, compute=1e-9, nvlink=nvlink
        )
        for fid in (0, 2)
    ]
    env.run()
    assert [run.started[1] for run in runs] == [seconds(552)] * 2

    # Host 1 gets every twelfth ID. Its compute timers took 1 and 13.
    # Reno sends 1,000 bytes and one more before the next window opens.
    assert [(uid, row.flow) for uid, row in rec.packets.items()] == [
        (25, 1),
        (37, 1),
        (49, 3),
        (61, 3),
    ]


def test_nvls_reuses_heads_and_clips_the_last_stripe() -> None:
    graph = rail.build(3, 3, 1, 1)
    env = simpy.Environment()
    messages = nvls_all_reduce(3, 23, heads=[0, 2], chunk_bytes=5, reduce=7e-9)
    run = Collective(
        Network(env, graph, 8e9), messages, range(3), compute=1e-9, nvlink=NVLink(8e9, 10e-9)
    )
    env.run()
    # Head 0 shares three stripes, head 2 shares two. The last has three bytes.
    starts = [run.started[m.id] for m in messages if not m.reduce]
    assert starts == [seconds(t) for t in (53, 48, 53, 48, 43) for _ in range(2)]
    assert run.completion_time == seconds(83)


def test_two_nvls_runs_have_separate_reduction_timers() -> None:
    env = simpy.Environment()
    net = Network(env, rail.build(2, 2, 1, 1), 8e9)
    nvlink = NVLink(8e9, 10e-9)
    messages = nvls_all_reduce(2, 5, reduce=7e-9)

    first = Collective(net, messages, [0, 1], nvlink=nvlink)
    second = Collective(net, messages, [0, 1], nvlink=nvlink, compute=3e-9)
    env.run()

    # Each run needs two 30 ns transfers and its own 7 + 5 ns head timer.
    assert first.completion_time == seconds(72)
    assert second.completion_time == seconds(75)


def test_shared_lane_and_dependencies() -> None:
    graph = rail.build(3, 3, 1, 1)
    env = simpy.Environment()
    messages = [
        Message(0, 0, 1, 8, ()),
        Message(1, 0, 1, 23, ()),
        Message(2, 0, 2, 1, (1,)),
        Message(3, 1, 2, 1, (1,)),
    ]
    run = Collective(
        Network(env, graph, 8e9), messages, [0, 1, 2], nvlink=NVLink(8e9, 10e-9, mtu=10)
    )
    env.run()
    # At one ns/byte the first two delays are 36 and 53 ns. The lane takes 35.
    assert [e.value for e in run.acked] == list(map(seconds, [1, 18, 19, 54]))
    assert [e.value for e in run.received] == list(map(seconds, [36, 53, 40, 75]))


def test_two_collectives_share_a_lane() -> None:
    """Days takes the time in flight from the shortest send of the whole run."""
    env = simpy.Environment()
    net = Network(env, rail.build(2, 2, 1, 1), 8e9)
    nvlink = NVLink(32e9, 25e-9)
    large = Collective(net, send_recv(2, 100_000), [0, 1], nvlink=nvlink, compute=1e-9)
    small = Collective(net, send_recv(2, 100), [0, 1], nvlink=nvlink, compute=1e-9)
    env.run()

    # The small send takes 50 + 25 + 25 = 100 ns, so the lane takes 99 ns. The
    # large one takes 50 + 25,000 + 250 ns and spends all but 99 at the sender.
    assert small.acked[0].value == seconds(2)
    assert small.received[0].value == seconds(101)
    assert large.acked[0].value == seconds(25_202)
    assert large.received[0].value == seconds(25_301)


def test_local_arrival_releases_before_a_tied_sender_timer() -> None:
    graph = rail.build(3, 3, 1, 1)
    env = simpy.Environment()
    messages = [
        Message(0, 0, 1, 1, ()),
        Message(1, 0, 1, 22, ()),
        Message(2, 0, 2, 1, (1,)),
        Message(3, 1, 2, 1, (0,)),
    ]
    run = Collective(Network(env, graph, 8e9), messages, range(3), nvlink=NVLink(8e9, 10e-9, mtu=1))
    env.run()
    assert run.received[0].value == run.acked[1].value == seconds(22)
    assert list(run.started) == [0, 1, 3, 2]


@pytest.mark.parametrize("model,first,third", [("port", 41, 32), ("load", 38, 41)])
def test_unequal_all_to_all_shares_only_local_bytes(
    model: str,
    first: int,
    third: int,
) -> None:
    graph = rail.build(4, 4, 1, 1)
    env = simpy.Environment()
    messages = expert_all_to_all(4, 17, seed=7, tokens=2, experts_per_rank=1)
    nvlink = NVLink(8e9, 10e-9, mtu=5, model=model)
    run = Collective(Network(env, graph, 8e9), messages, range(4), nvlink=nvlink)
    env.run()
    # 0 sends 8 and 5 bytes. 2 sends 4 and 9, but 0 receives 17 in total.
    received = {(m.src, m.dst): run.received[m.id].value for m in messages}
    assert received[0, 1] == seconds(first)
    assert received[2, 0] == seconds(third)


@pytest.mark.parametrize(
    "messages,end",
    [
        (ring_all_reduce(3, 1501), 869),
        (ring_all_gather(3, 1501), 435),
        (ring_reduce_scatter(3, 1501), 435),
        (ring_all_gather(3, 1501, channels=[[0, 2, 1], [2, 0, 1]]), 477),
    ],
)
def test_one_server_ring(messages: list[Message], end: int) -> None:
    graph = rail.build(3, 3, 1, 1)
    env = simpy.Environment()
    run = Collective(
        Network(env, graph, 8e9),
        messages,
        range(3),
        compute=1e-9,
        nvlink=NVLink(32e9, 25e-9),
    )
    env.run(until=run.done)
    assert env.now == run.completion_time == seconds(end)
    assert all(e.value == env.now for e in run.acked + run.received)


def test_empty_local_ring_waits_only_for_compute() -> None:
    env = simpy.Environment()
    net = Network(env, rail.build(2, 2, 1, 1), 8e9)
    messages = ring_all_reduce(2, 0)

    run = Collective(net, messages, [0, 1], compute=7e-9, nvlink=NVLink(32e9, 25e-9))
    env.run(until=run.done)

    assert run.completion_time == env.now == seconds(7)
    assert not run.started


@pytest.mark.parametrize("bad", [0, -1, nan, inf, -inf])
def test_nvlink_parameters(bad: float) -> None:
    with pytest.raises(ValueError, match="rate"):
        NVLink(bad, 25e-9)
    with pytest.raises(ValueError, match="delay"):
        NVLink(32e9, bad)


@pytest.mark.parametrize("missing", [True, False])
def test_nvlink_needs_server_labels(missing: bool) -> None:
    graph = rail.build(2, 2, 1, 1)
    net = Network(simpy.Environment(), graph, 8e9)
    nvlink = NVLink(32e9, 25e-9)

    # Look up the participating hosts when the collective starts.
    if missing:
        del graph.nodes[1]["server"]
    else:
        graph.nodes[1]["server"] = None

    with pytest.raises(ValueError, match="server"):
        Collective(net, send_recv(2, 10), [0, 1], nvlink=nvlink)


def test_invalid_nvlink_options() -> None:
    graph = rail.build(4, 2, 2, 1)
    with pytest.raises(ValueError, match="rate"):
        NVLink(8000.5, 25e-9)
    with pytest.raises(ValueError, match="delay"):
        NVLink(32e9, 0.1e-9)
    with pytest.raises(ValueError, match="model"):
        NVLink(32e9, 25e-9, model="other")
    with pytest.raises(ValueError, match="mtu"):
        NVLink(32e9, 25e-9, mtu=0)
    with pytest.raises(ValueError, match="reduce"):
        nvls_all_reduce(2, 10, reduce=-1)
    nvlink = NVLink(32e9, 25e-9)
    net = Network(simpy.Environment(), graph, 8e9)
    with pytest.raises(ValueError, match="one server"):
        Collective(net, nvls_all_reduce(2, 10), [0, 2], nvlink=nvlink)
    with pytest.raises(ValueError, match="byte"):
        Collective(net, ring_all_reduce(2, 3), [0, 1], nvlink=nvlink)
