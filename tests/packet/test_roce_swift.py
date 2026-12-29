"""Swift over a shared card. At 8 Gbit/s a byte takes one nanosecond."""

import json

import networkx as nx
import pytest
import simpy

from ns.flow.flow import Flow
from ns.flow.hpcc import HPCC
from ns.flow.swift import Q16, Swift
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink, SwiftSink
from ns.packet.sink import PacketSink
from ns.packet.swift import SwiftRoCE
from ns.scheduler.fifo import FIFOServer
from ns.switch.switch import SimplePacketSwitch
from ns.topos.network import Network
from ns.utils.recorder import Tap
from ns.utils.schedule import call_at, seconds, to_ns
from scripts.days_reference import FIXTURES

LINK = 8_000_000_000


def test_days_windows_delays_and_turns_at_every_ack() -> None:
    env = simpy.Environment()
    path = [0, "a", "b", 1]
    graph = nx.path_graph(path)
    graph.add_nodes_from([0, 1], type="host")
    graph.add_nodes_from(["a", "b"], type="switch")
    graph["a"]["b"]["rate"] = LINK // 2
    net = Network(env, graph, LINK, delay=seconds(100))
    net.route(0, path)
    a, b = net.hosts[0], net.hosts[1]

    cc = Swift(base_target_ns=1500, hop_ns=0, initial_cwnd=2)
    sink = SwiftSink(env, host=b, size=5000, rx_service_rate=LINK)
    sender = SwiftRoCE(
        env, Flow(0, 0, 1, size=5000, path=path), host=a, mtu=1000, rto=30e-6, cc=cc, sink=sink
    )
    expected = json.loads((FIXTURES / "swift.json").read_text())["observed"]
    replies = iter(expected["feedback"])
    starts: list[int] = []

    def feedback(packet: Packet) -> None:
        row = next(replies)
        a.put(packet)
        assert (to_ns(env.now), packet.uid) == (row["time_ns"], row["payload"])
        assert sender.snd_una == cc.snd_una == row["snd_una"]
        assert cc.fcwnd_q16 == row["fcwnd_q16"]
        assert cc.ncwnd_q16 == row["ncwnd_q16"]
        assert cc.gap == row["inter_packet_gap_ns"]
        assert cc.smoothed_rtt_ns == row["smoothed_rtt_ns"]
        assert cc.smoothed_delay_ns == row["smoothed_delay_ns"]

    sender.on_frame = lambda p: starts.append(to_ns(p.time))
    net.wires["a", 0].out = Tap(feedback)
    env.run()
    assert next(replies, None) is None
    assert starts == [0, 1000, 6856, 16568, 35992]
    assert sender.action.triggered and [to_ns(env.now)] == expected["last_ack_ns"]
    assert sender.bytes_emitted == sink.bytes_delivered == 5000
    assert sender.timeouts == sender.retransmissions == 0


@pytest.mark.parametrize("switches", [0, 1, 3])
def test_a_routed_flow_counts_its_links_without_a_path(switches: int) -> None:
    env = simpy.Environment()
    path = ["a", *range(switches), "b"]
    graph = nx.path_graph(path)
    graph.add_nodes_from(range(switches), type="switch")
    graph.add_nodes_from(["a", "b"], type="host")
    net = Network(env, graph, LINK)
    net.route(0, path)

    cc = Swift(base_target_ns=5000, hop_ns=1000)
    sink = SwiftSink(env, host=net.hosts["b"], size=3000)
    flow = Flow(0, "a", "b", size=3000)
    sender = SwiftRoCE(env, flow, host=net.hosts["a"], mtu=1000, rto=1e-3, cc=cc, sink=sink)
    env.run()
    assert cc.hops == switches + 1
    assert cc.target_delay == 5000 + 1000 * (switches + 1)
    assert sender.snd_una == 3000


def test_hpcc_on_a_network_without_telemetry_says_how_to_turn_it_on() -> None:
    env = simpy.Environment()
    graph = nx.path_graph(["a", 0, "b"])
    graph.add_node(0, type="switch")
    graph.add_nodes_from(["a", "b"], type="host")
    net = Network(env, graph, LINK)
    net.route(0, ["a", 0, "b"])

    sink = RoCESink(env, host=net.hosts["b"], size=3000)
    flow, cc = Flow(0, "a", "b", size=3000), HPCC(10_000, LINK)
    RoCEPacketGenerator(env, flow, host=net.hosts["a"], mtu=1000, rto=1e-3, cc=cc, sink=sink)
    with pytest.raises(ValueError, match="telemetry=True"):
        env.run()


def test_a_buffer_smaller_than_a_frame_is_refused() -> None:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    sink = SwiftSink(env, host=b, size=5000, rx_bytes=900)
    with pytest.raises(ValueError, match="rx_bytes=900 cannot hold a frame of 1000 bytes"):
        SwiftRoCE(env, Flow(0, 0, 1, size=5000), host=a, mtu=1000, rto=0, cc=Swift(), sink=sink)


def test_fabric_delay_excludes_only_the_wait_on_the_reply_card() -> None:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    a.out, b.out = b, a
    cc = Swift()
    sink = SwiftSink(env, host=b, size=100, ack_size=10)
    SwiftRoCE(env, Flow(0, 0, 1, size=100), host=a, mtu=100, rto=0, cc=cc, sink=sink)

    # The sender cannot start until 31 ns. The ACK joins the other card
    # at 131 ns and goes ahead of its second ordinary packet at 300 ns.
    a.pause(0)
    call_at(env, 31, a.resume, 0)
    a.receivers[9] = PacketSink(env)
    for i in range(2):
        b.tx.put(Packet(0, 300, i, flow_id=9))
    env.run(until=seconds(311))
    assert cc.snd_una == 100
    assert cc.smoothed_rtt_ns == 310 - 31
    assert cc.smoothed_delay_ns == 100 + 10


@pytest.mark.parametrize(("packets", "capacity"), [(1, 1000), (10, 100)])
@pytest.mark.parametrize("observe", [False, True])
def test_arrival_beats_tied_drain_and_a_gap_also_uses_space(
    packets: int, capacity: int, observe: bool
) -> None:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    replies: list[Packet] = []
    a.out, b.out = b, Tap(replies.append)
    sink = SwiftSink(
        env, host=b, size=400, rx_packets=packets, rx_bytes=capacity, rx_service_rate=LINK
    )
    cc = Swift(initial_cwnd=4, ema_alpha=1)
    SwiftRoCE(env, Flow(0, 0, 1, size=400), host=a, mtu=100, rto=0, cc=cc, sink=sink)
    while env.peek() < float("inf"):
        if observe:
            assert sink.used_bytes == 100 * sink.used_packets
            assert sink.rx_level in (0, 31)
        env.step()

    # Both 200 and 400 are drain times. Neither arrival fits. The packet
    # at 300 finds a gap, yet still occupies a slot until 400.
    assert [(p.kind, p.ack) for p in replies] == [
        ("swift_ack", 100),
        ("swift_resource_nack", 100),
        ("swift_nack", 100),
        ("swift_resource_nack", 100),
    ]
    for reply in replies:
        assert reply.is_roce_control and reply.rx_level == 31
    assert sink.bytes_received[0] == 400 and sink.bytes_delivered == 100
    assert sink.used_bytes == sink.used_packets == sink.rx_level == 0


def test_short_tail_samples_the_packet_and_byte_pools_on_every_change() -> None:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    replies: list[Packet] = []
    a.out, b.out = b, Tap(replies.append)
    sink = SwiftSink(env, host=b, size=250, rx_packets=2, rx_bytes=250, rx_service_rate=LINK)
    cc = Swift(initial_cwnd=3, ema_alpha=0.5)
    SwiftRoCE(env, Flow(0, 0, 1, size=250), host=a, mtu=100, rto=0, cc=cc, sink=sink)
    env.run()

    # Packet fill on the 32-level scale is 16, 32, 16 (drain), 32.
    # Half of each change enters the moving average. The tail counts as
    # one packet even though its byte sample is smaller.
    assert [p.rx_level for p in replies] == [8, 20, 25]
    assert sink.bytes_delivered == 250
    assert to_ns(env.now) == 200 + 2 * 64  # The second ACK held up the third.
    assert sink.used_bytes == 50


def test_full_receiver_rewinds_without_timing_the_gap() -> None:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    a.out, b.out = b, a
    sink = SwiftSink(env, host=b, size=200, rx_packets=1, rx_service_rate=LINK // 2, ack_size=10)
    cc = Swift(max_cwnd=1)
    sender = SwiftRoCE(
        env, Flow(0, 0, 1, size=200), host=a, mtu=100, rto=seconds(150), cc=cc, sink=sink
    )
    env.run(until=seconds(221))
    assert sender.snd_una == sender.next_psn == 100
    assert cc.fcwnd_q16 == Q16 and cc.ncwnd_q16 == Q16 // 2
    assert cc.gap == 220
    assert sender.timer is not None and sender.timer.stopped
    env.run()
    assert [to_ns(t) for t in sink.packet_times[0]] == [0, 110, 330]
    assert sender.retransmissions == 1 and sender.timeouts == 0
    assert sender.action.triggered and to_ns(env.now) == 440


def test_lost_first_frame_replays_the_suffix_including_a_short_tail() -> None:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    starts: list[tuple[int, int]] = []

    def lose_first(packet: Packet) -> None:
        starts.append((to_ns(packet.time), packet.packet_id))
        if len(starts) > 1:
            b.put(packet)

    a.out, b.out = Tap(lose_first), a
    sink = SwiftSink(env, host=b, size=150, ack_size=10)
    sender = SwiftRoCE(
        env, Flow(0, 0, 1, size=150), host=a, mtu=100, rto=0, sink=sink, cc=Swift(initial_cwnd=2)
    )
    env.run()
    assert starts == [(0, 0), (100, 100), (160, 0), (270, 100)]
    assert sender.retransmissions == 2 and sender.snd_una == 150
    assert sink.bytes_delivered == 150 and sink.bytes_received[0] == 200
    assert to_ns(env.now) == 330


def test_delayed_ack_with_one_packet_window_can_stall_without_a_timeout() -> None:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    a.out, b.out = b, a
    sink = SwiftSink(env, host=b, size=3000, ack_every_packets=3)
    sender = SwiftRoCE(
        env, Flow(0, 0, 1, size=3000), host=a, mtu=1000, rto=0, sink=sink, cc=Swift()
    )
    env.run()
    assert sink.bytes_delivered == sender.bytes_emitted == 1000
    assert sender.snd_una == 0 and not sender.action.triggered


def test_only_a_frame_in_flight_can_time_out() -> None:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    cc = Swift(max_cwnd=1, min_cwnd=0.125)
    sink = SwiftSink(env, host=b, size=200, ack_size=10)
    sender = SwiftRoCE(
        env, Flow(0, 0, 1, size=200), host=a, mtu=100, rto=seconds(200), cc=cc, sink=sink
    )
    starts: list[tuple[int, float]] = []

    def lose_five(packet: Packet) -> None:
        starts.append((to_ns(packet.time), cc.cwnd))
        if packet.packet_id == 0 or sender.timeouts >= 5:
            b.put(packet)

    a.out, b.out = Tap(lose_five), a
    env.run(until=seconds(1211))
    # A valid sample gives a 220 ns RTO after the first timeout. The
    # fifth puts the window at its floor, a gap longer than the RTO.
    assert sender.rto_ns == cc.rto_ns == 220
    assert cc.retransmit_count == 5 and cc.gap == 880
    env.run()
    assert starts == [
        (0, 1),
        (110, 1),
        (330, 0.5),
        (550, 0.5),
        (770, 0.5),
        (990, 0.5),
        (1870, 0.125),
    ]
    assert sender.retransmissions == sender.timeouts == 5
    assert cc.retransmit_count == 0
    assert sender.action.triggered and to_ns(env.now) == 1980


def test_chain_retains_frames_until_the_last_stage_and_measures_all_stages() -> None:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    switch = SimplePacketSwitch(env, 1, LINK, buffer_size=3, telemetry=True)
    buffer, output = switch.egress_ports[0], switch.ports[0]
    assert isinstance(output, FIFOServer)
    before = FIFOServer(env, LINK * 2, zero_buffer=True, zero_downstream_buffer=True)
    after = FIFOServer(env, LINK // 2, zero_buffer=True)
    a.out, buffer.out, before.out = buffer, before, output
    output.zero_downstream_buffer = True
    output.out, after.out, b.out = after, b, a

    cc = Swift(initial_cwnd=3, ema_alpha=1)
    sink = SwiftSink(env, host=b, size=300, ack_size=10)
    sender = SwiftRoCE(
        env, Flow(0, 0, 1, size=300, path=[0, "s", 1]), host=a, mtu=100, rto=1e-6, cc=cc, sink=sink
    )

    env.run(until=seconds(449))
    assert buffer.packet_count == 3 and buffer.byte_size == 300
    env.run(until=seconds(461))
    assert buffer.packet_count == 2 and buffer.byte_size == 200
    assert cc.smoothed_delay_ns == 100 + 50 + 100 + 200 + 10
    assert cc.target_delay == 25000 + 2 * 1000
    env.run()
    assert sender.snd_una == sink.bytes_delivered == 300
    assert buffer.packet_count == buffer.byte_size == 0
    assert not before.stores[0].items and not output.stores[0].items


def test_hpcc_and_swift_can_share_a_card_and_switch_in_python() -> None:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    a.out = port = FIFOServer(env, LINK, telemetry=True)
    port.out, b.out = b, a
    fast = RoCESink(env, host=b, size=300)
    slow = SwiftSink(env, host=b, size=300, rx_packets=1, rx_service_rate=LINK // 4)
    hpcc = RoCEPacketGenerator(
        env,
        Flow(0, 0, 1, size=300, path=[0, "s", 1]),
        host=a,
        mtu=100,
        rto=10e-6,
        cc=HPCC(400, LINK, int_bytes_per_hop=8),
        sink=fast,
    )
    swift = SwiftRoCE(
        env, Flow(1, 0, 1, size=300), host=a, mtu=100, rto=10e-6, cc=Swift(), sink=slow
    )
    env.run()
    assert hpcc.action.triggered and swift.action.triggered
    assert fast.bytes_delivered == slow.bytes_delivered == 300
    assert fast.bytes_received[0] == 324
    assert slow.bytes_received[1] > 300


@pytest.mark.parametrize(("ack_ns", "timeouts"), [(230, 0), (240, 1)])
def test_last_ack_wins_a_timeout_tie_or_cancels_a_paced_replay(ack_ns: int, timeouts: int) -> None:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    a.out = b

    def delay_last(packet: Packet) -> None:
        if packet.ack == 200:
            call_at(env, ack_ns, a.put, packet)
        else:
            a.put(packet)

    b.out = Tap(delay_last)
    cc = Swift(max_cwnd=1)
    sink = SwiftSink(env, host=b, size=200, ack_size=10)
    sender = SwiftRoCE(
        env, Flow(0, 0, 1, size=200), host=a, mtu=100, rto=seconds(120), cc=cc, sink=sink
    )
    env.run()
    assert sender.action.triggered and to_ns(env.now) == ack_ns
    assert sender.timeouts == timeouts and sender.retransmissions == 0
    assert sender.timer is not None and sender.timer.stopped


def test_a_duplicate_after_a_lost_ack_still_needs_receive_space() -> None:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    a.out = b
    replies: list[Packet] = []

    def lose_first(packet: Packet) -> None:
        replies.append(packet)
        if len(replies) > 1:
            a.put(packet)

    b.out = Tap(lose_first)
    sink = SwiftSink(env, host=b, size=100, rx_packets=1, rx_service_rate=LINK // 10)
    sender = SwiftRoCE(
        env, Flow(0, 0, 1, size=100), host=a, mtu=100, rto=seconds(200), cc=Swift(), sink=sink
    )
    env.run()
    assert [p.kind for p in replies] == ["swift_ack", "swift_resource_nack"]
    assert sender.timeouts == sender.retransmissions == 1
    assert sender.snd_una == sink.bytes_delivered == 100
    assert sink.used_bytes == 100 and to_ns(env.now) == 364


def test_invalid_pair_leaves_no_sender_or_timer_behind() -> None:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    sink = SwiftSink(env, host=b, size=100)
    flow = Flow(0, 0, 1, size=100)
    cc = Swift()
    with pytest.raises(ValueError, match="SwiftRoCE"):
        RoCEPacketGenerator(env, flow, host=a, mtu=100, rto=0, sink=sink)
    with pytest.raises(ValueError, match="total_bytes.*200.*100"):
        SwiftRoCE(env, flow, host=a, mtu=100, rto=0, cc=Swift(total_bytes=200), sink=sink)
    with pytest.raises(ValueError, match="different hosts"):
        SwiftRoCE(env, flow, host=b, mtu=100, rto=0, cc=cc, sink=sink)
    with pytest.raises(ValueError, match="rto"):
        SwiftRoCE(env, flow, host=a, mtu=100, rto=float("inf"), cc=cc, sink=sink)
    with pytest.raises(ValueError, match="path"):
        SwiftRoCE(env, Flow(0, 0, 1, size=100, path=[0]), host=a, mtu=100, rto=0, cc=cc, sink=sink)
    assert env.peek() == float("inf") and not a.senders and not b.receivers
    SwiftRoCE(env, flow, host=a, mtu=100, rto=0, cc=cc, sink=sink)
    with pytest.raises(ValueError, match="fresh"):
        SwiftRoCE(env, Flow(1, 0, 1, size=100), host=a, mtu=100, rto=0, cc=Swift(), sink=sink)
    with pytest.raises(ValueError, match="fresh"):
        SwiftRoCE(
            env,
            Flow(1, 0, 1, size=100),
            host=a,
            mtu=100,
            rto=0,
            cc=cc,
            sink=SwiftSink(env, host=b, size=100),
        )


def test_swift_returns_fill_and_timing_without_echoing_ecn() -> None:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    replies: list[Packet] = []
    a.out, b.out = b, Tap(replies.append)
    sink = SwiftSink(env, host=b, size=100, rx_packets=1)
    sender = SwiftRoCE(env, Flow(0, 0, 1, size=100), host=a, mtu=100, rto=0, cc=Swift(), sink=sink)

    def mark(packet: Packet) -> None:
        assert packet.ect
        packet.ce = True

    sender.on_frame = mark
    env.run()
    (reply,) = replies
    assert reply.rx_level == 8 and reply.turnaround_ns == 0
    assert not reply.ece


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"min_cwnd": 0}, "min_cwnd"),
        ({"initial_cwnd": 5, "max_cwnd": 4}, "initial_cwnd"),
        ({"max_cwnd": 65537}, "max_cwnd"),
        ({"min_cwnd": 1, "max_cwnd": 1, "flow_scale_ns": 1}, "flow_scale_ns"),
        ({"base_target_ns": -1}, "base_target_ns"),
        ({"ai": 0}, "ai"),
        ({"beta": 2}, "beta"),
        ({"max_cut": 1}, "max_cut"),
        ({"ema_alpha": 0}, "ema_alpha"),
        ({"rx_target": 32}, "rx_target"),
    ],
)
def test_invalid_swift_settings(params: dict[str, int], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        Swift(**params)


def test_invalid_receive_capacity_and_rate() -> None:
    env = simpy.Environment()
    b = Host(env, LINK)
    with pytest.raises(ValueError, match="rx_service_rate.*bits/s"):
        SwiftSink(env, host=b, size=100, rx_service_rate=0.5)
    with pytest.raises(ValueError, match="rx_packets.*4096"):
        SwiftSink(env, host=b, size=100, rx_packets=4097)
    with pytest.raises(ValueError, match="rx_bytes"):
        SwiftSink(env, host=b, size=100, rx_bytes=0)
    with pytest.raises(ValueError, match="environment"):
        SwiftSink(simpy.Environment(), host=b, size=100)


def test_missing_or_inconsistent_reply_timestamps_do_not_advance_the_window() -> None:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    a.out = PacketSink(env)
    sink = SwiftSink(env, host=b, size=200)
    cc = Swift()
    sender = SwiftRoCE(env, Flow(0, 0, 1, size=200), host=a, mtu=100, rto=0, cc=cc, sink=sink)
    env.run()

    reply = Packet(0, 10, 0)
    reply.kind = "swift_ack"
    reply.ack = 100
    reply.sent_time = 0
    with pytest.raises(ValueError, match="card"):
        sender.put(reply)
    reply.turnaround_ns = 101
    with pytest.raises(ValueError, match="turnaround"):
        sender.put(reply)
    reply.turnaround_ns = 0
    reply.ack = 50
    with pytest.raises(ValueError, match="boundary"):
        sender.put(reply)
    assert cc.snd_una == sender.snd_una == 0 and not cc.has_sample
