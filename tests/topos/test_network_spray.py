"""Per-packet routes through hosts, switches and shared buffers."""

from itertools import pairwise

import pytest
import simpy

from ns.flow.cc import TCPReno
from ns.flow.flow import Flow
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.scheduler.base import Scheduler
from ns.scheduler.fifo import FIFOServer
from ns.topos import fattree, rail
from ns.topos.network import Network
from ns.topos.routing import all_shortest_paths, spray
from ns.utils.schedule import seconds


def test_ecmp_permutes_entropy_values_that_can_share_a_path() -> None:
    """Days' spray_permute scenario with eight entropy values and mode ecmp."""
    env = simpy.Environment()
    graph = fattree.build(4)
    graph.remove_nodes_from(range(21, 36, 2))
    net = Network(env, graph, rate=8e9, delay=100e-9)
    paths = all_shortest_paths(graph, 20, 32)
    net.spray(0, paths, mode="ecmp", seed=7, flow_key=7044965913799401231, entropy_count=8)
    net.hosts[32].receivers[0] = sink = PacketSink(env)

    packets = [Packet(0, 1000, i) for i in range(8)]
    for packet in packets:
        net.hosts[20].tx.put(packet)
    env.run()

    # Days visits values 7, 0, 1, ..., 6. The first six choose the same
    # aggregation and core switches, even though every value is different.
    assert [packet.spray_value for packet in packets] == [7, 0, 1, 2, 3, 4, 5, 6]
    assert [packet.spray_index for packet in packets] == [1, 1, 1, 1, 1, 1, 0, 2]
    assert [net.switches[i].demux.packets_received for i in range(4)] == [1, 6, 1, 0]
    assert sink.bytes_received[0] == 8000


@pytest.mark.parametrize("entropy_count", [None, 0, 65537])
def test_ecmp_requires_a_nonempty_16_bit_domain(entropy_count: int | None) -> None:
    graph = rail.build(4, 2, 2, 2)
    net = Network(simpy.Environment(), graph, rate=8e9)
    paths = all_shortest_paths(graph, 1, 2)
    with pytest.raises(ValueError, match="entropy_count"):
        net.spray(0, paths, mode="ecmp", entropy_count=entropy_count)
    with pytest.raises(ValueError, match="entropy_count"):
        net.spray(0, paths, mode="permute", entropy_count=2)

    # Rejected settings must leave the flow free to route.
    net.spray(0, paths, mode="ecmp", entropy_count=1)


@pytest.mark.parametrize("mode", ["random", "permute"])
def test_each_flow_counts_its_own_attempts(mode: str) -> None:
    env = simpy.Environment()
    graph = fattree.build(4)
    net = Network(env, graph, rate=8e9)
    paths = all_shortest_paths(graph, 20, 32)
    src, dst = net.hosts[20], net.hosts[32]

    # All three flows share the same host link. One always takes the last path.
    net.route(1, paths[-1])
    net.spray(2, paths, mode=mode, seed=7)
    net.spray(3, paths, mode=mode, seed=7, flow_key=0)
    sink = PacketSink(env)
    for fid in (1, 2, 3):
        dst.receivers[fid] = sink

    # Reusing a byte offset models a retransmission. Its new attempt gets
    # another turn even though its packet_id is unchanged.
    packets = [Packet(0, 10, 0, flow_id=fid) for _ in range(8) for fid in (1, 2, 3)]
    for packet in packets:
        src.tx.put(packet)
    env.run()

    assert sink.packets_received == {1: 8, 2: 8, 3: 8}
    for fid, key in [(1, None), (2, 2), (3, 0)]:
        for n, packet in enumerate(packets[fid - 1 :: 3]):
            path = paths[-1] if key is None else spray(paths, key, n, mode, seed=7)
            assert packet.spray_index == (None if key is None else paths.index(path))

            # Check each output, including the second switch's choice of core.
            ports = [f"{u}_{net.port_numbers[u, v]}" for u, v in pairwise(path[1:])]
            assert list(packet.perhop_time) == ports


def test_tcp_retry_after_a_drop_uses_the_other_path() -> None:
    env = simpy.Environment()
    graph = rail.build(4, 2, 2, 2)
    net = Network(env, graph, rate=8e9)
    paths = all_shortest_paths(graph, 1, 2)
    net.spray(0, paths)

    # Refuse every packet on the first chosen uplink. A retry that kept
    # the same path would never reach its destination.
    _, u, v, _, _ = spray(paths, 0, 0, "permute")
    closed = net.switches[u].egress_ports[net.port_numbers[u, v]]
    closed.qlimit = 0
    src, dst = net.hosts[1], net.hosts[2]
    dst.receivers[0] = sink = TCPSink(env, host=dst)
    cc = TCPReno(mss=1000, cwnd=1000)
    sender = TCPPacketGenerator(env, Flow(0, 1, 2, size=1000), cc, host=src)
    env.run(until=2)

    # The first TCP timeout takes one second, then each of four links
    # takes 1000 ns to serialize the 1000-byte segment at 8 Gbit/s.
    assert closed.packets_dropped == 1
    assert sink.arrivals[0] == [seconds(1_000_004_000)]
    assert sender.last_ack == 1000


@pytest.mark.parametrize("reply_index", [None, 1])
def test_replies_do_not_consume_turns_even_with_a_fixed_path(reply_index: int | None) -> None:
    env = simpy.Environment()
    graph = rail.build(4, 2, 2, 2)
    net = Network(env, graph, rate=8e9)
    paths = all_shortest_paths(graph, 1, 2)
    reply = None if reply_index is None else paths[reply_index][::-1]
    net.spray("data", paths, flow_key=5, reply_path=reply)
    src, dst = net.hosts[1], net.hosts[2]
    src.senders["data"] = replies = PacketSink(env)
    dst.receivers["data"] = data = PacketSink(env)

    # An ECN echo can acknowledge byte zero. A CNP has no ACK number at all.
    for kind in ("tcp_ack", "roce_ack", "roce_nack", "dcqcn_cnp"):
        trigger = Packet(env.now, 100, 0, flow_id="data")
        src.tx.put(trigger)
        env.run()
        packet = Packet(env.now, 64, 0, flow_id="data")
        packet.kind = kind
        packet.spray_index = trigger.spray_index
        if kind != "dcqcn_cnp":
            packet.ack = 0
            packet.ece = True
        dst.tx.put(packet)
        env.run()
        assert packet.spray_index == trigger.spray_index

    # Two rounds put two data packets on each spine. Only an explicit
    # reply_path sends all four replies through one spine.
    assert data.bytes_received == {"data": 400}
    assert replies.bytes_received == {"data": 256}
    for i, path in enumerate(paths):
        expected = 4 if reply_index is None else (6 if i == reply_index else 2)
        assert net.switches[path[2]].demux.packets_received == expected


@pytest.mark.parametrize("mode", ["permute", "ecmp", "feedback"])
def test_sprayed_output_shares_one_buffer_across_three_stages(mode: str) -> None:
    env = simpy.Environment()
    graph = rail.build(4, 2, 2, 2)
    net = Network(env, graph, rate=8e9, server="DRR", weights={7: 1}, buffer_size=2)
    paths = all_shortest_paths(graph, 1, 2)
    if mode == "feedback":
        net.spray(7, paths, mode=mode, seed=3, entropy_count=2, hold=1e-6, saturated_pct=100)
    elif mode == "ecmp":
        net.spray(7, paths, mode=mode, seed=3, entropy_count=2)
    else:
        net.spray(7, paths)
    net.hosts[2].receivers[7] = sink = PacketSink(env)

    # Both seeds take path zero first and visit each spine once per round.
    # Put a FIFO before the DRR scheduler and a slower one after it on this
    # first uplink. All three stages share the switch buffer.
    _, u, v, _, _ = paths[0]
    buffer = net.switches[u].egress_ports[net.port_numbers[u, v]]
    port = net.ports[u, v]
    assert isinstance(port, Scheduler)
    before = FIFOServer(env, 8e9, zero_buffer=True, zero_downstream_buffer=True)
    after = FIFOServer(env, 1e9, zero_buffer=True)
    buffer.out, before.out = before, port
    port.zero_downstream_buffer = True
    port.out, after.out = after, net.wires[u, v]

    for i in range(8):
        net.hosts[1].tx.put(Packet(0, 10, i, flow_id=7))

    # A 10-byte packet takes 10 ns on each fast stage and 80 ns on the slow
    # one. No space is free until the slow stage releases it at 110 ns.
    env.run(until=seconds(100))
    assert (buffer.packets_received, buffer.packets_dropped) == (4, 2)
    assert (buffer.packet_count, buffer.byte_size) == (2, 20)
    env.run()

    # The other four packets all arrived first. The two retained packets
    # crossed two more fast links after the slow stage.
    assert sink.packets_received[7] == 6
    assert sink.arrivals[7][-2:] == [seconds(130), seconds(210)]
    assert buffer.packet_count == buffer.byte_size == 0


@pytest.mark.parametrize(
    "bad, message",
    [
        ([], "host"),
        ([0, 12, 99, 13, 1], "99"),
        ([0, 12, 14, 13, 1], "link"),
        ([0, 12, 16, 12, 2], "repeat"),
        ([0, 12, 16, 13, 3], "hosts"),
        ([2, 12, 16, 13, 1], "hosts"),
        ([0, 12, 16, 14, 17, 13, 1], "number of links"),
    ],
)
def test_rejected_path_leaves_all_tables_untouched(bad: list[int], message: str) -> None:
    graph = rail.build(8, 2, 2, 2)
    net = Network(simpy.Environment(), graph, rate=8e9)
    paths = all_shortest_paths(graph, 0, 1)
    with pytest.raises(ValueError, match=message):
        net.spray(0, [*paths, bad])
    with pytest.raises(ValueError, match="reply"):
        net.spray(0, paths, reply_path=paths[0])

    for switch in net.switches.values():
        assert 0 not in switch.demux.fib
        assert 0 not in switch.demux.feedback
    net.spray(0, paths)
    with pytest.raises(ValueError, match="already"):
        net.route(0, paths[0])


def test_spraying_requires_paths_a_supported_mode_and_a_numeric_key() -> None:
    graph = rail.build(4, 2, 2, 2)
    net = Network(simpy.Environment(), graph, rate=8e9)
    paths = all_shortest_paths(graph, 0, 2)
    with pytest.raises(ValueError, match="path"):
        net.spray(0, [])
    with pytest.raises(ValueError, match="permute"):
        net.spray(0, paths, mode="round_robin")
    with pytest.raises(ValueError, match="flow_key"):
        net.spray("stream", paths)

    net.route(0, paths[0])
    with pytest.raises(ValueError, match="already"):
        net.spray(0, paths)
