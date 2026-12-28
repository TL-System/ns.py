"""PLB beside Swift: which reply runs it, which label a frame gets, and whole runs on a fat tree."""

from fractions import Fraction

import networkx as nx
import pytest
import simpy

from ns.demux.flow_label import FlowLabels
from ns.flow.flow import Flow
from ns.flow.plb import PLB
from ns.flow.swift import Swift
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.roce_sink import SwiftSink
from ns.packet.sink import PacketSink
from ns.packet.swift import SwiftRoCE
from ns.topos import fattree
from ns.topos.network import Network
from ns.topos.routing import all_shortest_paths, spray_flow_key
from ns.utils.recorder import Tap
from ns.utils.schedule import call_at, seconds, to_ns

ONE = 1 << 16
LINK = 8_000_000_000  # One byte per nanosecond.


# Falcon 1.2.0 §10.4 beside §10.3. 10 packets of 1000 bytes. 4 have left at 1000 ns and before,
# none is acknowledged, and both windows are 2 packets. The target is 1000 ns. The reply comes at
# 5000 ns for a frame that left at 1000 ns and that the receiver held for 500 ns: the round trip is
# 4000 ns and the delay 3500 ns, so it is congested. One congested round stands before it, and two
# move the flow.


def swift_sender(cc: Swift | None = None) -> SwiftRoCE:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    a.out = b.out = PacketSink(env)
    a.flow_labels[0] = FlowLabels(42, spray_flow_key(42, 7, 0, 5))

    # The start is out of reach, so that only the test makes the sender act.
    flow = Flow(0, 0, 5, size=10_000, start_time=1, path=[0, "s1", "s2", "s3", 5])
    if cc is None:
        cc = Swift(base_target_ns=1000, hop_ns=0, initial_cwnd=2, ema_alpha=1)
    sink = SwiftSink(env, host=b, size=10_000)
    plb = PLB(attempt_threshold=2)
    sender = SwiftRoCE(env, flow, host=a, mtu=1000, rto=100e-6, cc=cc, sink=sink, plb=plb)
    sender.next_psn = sender.bytes_emitted = 4000
    sender._last_frame_ns = 1000
    plb.congested_rounds = 1
    return sender


def after(sender: SwiftRoCE, kind: str, ack: int) -> tuple[int, int, tuple[int, ...]]:
    """First unacknowledged byte, network window, then the four numbers of PLB."""
    env = sender.env
    env.run(until=seconds(5000))
    reply = Packet(0, 64, 0, flow_id=0)
    reply.kind, reply.ack = "swift_" + kind, ack
    reply.sent_time, reply.turnaround_ns = seconds(1000), 500
    sender.put(reply)
    plb, cc = sender.plb, sender._swift
    assert plb is not None
    state = plb.acked, plb.congested, plb.congested_rounds, plb.moves
    return cc.snd_una, cc.fcwnd_q16, state


def test_an_ack_of_two_packets_fills_the_window_and_moves_the_flow() -> None:
    sender = swift_sender()
    assert after(sender, "ack", 2000) == (2000, ONE, (0, 0, 0, 1))
    assert sender.flow_label == 884988


def test_an_ack_of_one_packet_does_not_as_the_window_before_it_counts() -> None:
    sender = swift_sender()
    assert after(sender, "ack", 1000) == (1000, ONE, (1, 1, 1, 0))
    assert sender.flow_label == 643263


def test_a_nack_runs_the_rule_in_the_same_way() -> None:
    assert after(swift_sender(), "nack", 2000) == (2000, ONE, (0, 0, 0, 1))


def test_a_nack_without_a_new_packet_adds_nothing_to_the_round() -> None:
    assert after(swift_sender(), "nack", 0) == (0, ONE, (0, 0, 1, 0))


def test_a_nack_for_the_receive_buffer_does_not_run_it() -> None:
    assert after(swift_sender(), "resource_nack", 2000) == (2000, ONE, (0, 0, 1, 0))


def test_an_ack_behind_the_first_unacknowledged_byte_changes_nothing() -> None:
    sender = swift_sender()
    sender.snd_una = sender._swift.snd_una = 2000
    assert after(sender, "ack", 1000) == (2000, 2 * ONE, (0, 0, 1, 0))


def test_the_ack_that_ends_the_flow_does_not_run_it() -> None:
    sender = swift_sender()
    sender.next_psn = sender.bytes_emitted = 10_000
    assert after(sender, "ack", 10_000) == (10_000, 2 * ONE, (0, 0, 1, 0))


def test_a_timeout_leaves_plb_as_it_is() -> None:
    sender = swift_sender()
    sender.env.run(until=seconds(101_000))
    sender._timeout(0)
    plb = sender.plb
    assert plb is not None
    assert sender.next_psn == 0
    assert (plb.acked, plb.congested, plb.congested_rounds, plb.moves) == (0, 0, 1, 0)
    assert sender.flow_label == 643263


def test_the_target_is_that_of_the_window_before_the_ack() -> None:
    # Flow scaling adds 1000 ns at the smallest window, 1 packet, and nothing at the largest, 4.
    cc = Swift(
        base_target_ns=1000,
        hop_ns=0,
        ema_alpha=1,
        flow_scale_ns=1000,
        min_cwnd=1,
        max_cwnd=4,
    )
    assert cc.target_delay == 2000
    cc.fcwnd_q16 = 4 * ONE
    assert cc.target_delay == 1000

    # The sender gives PLB the target that Swift compared with. This ACK cuts the window from 4
    # packets to 2, which raises the target.
    cc.ncwnd_q16 = 4 * ONE
    sender = swift_sender(cc)
    plb = sender.plb
    assert plb is not None
    seen: list[tuple[int, ...]] = []
    rule = plb.on_ack

    def on_ack(packets: int, delay_ns: int, target_ns: int, window_q16: int) -> bool:
        seen.append((packets, delay_ns, target_ns, window_q16))
        return rule(packets, delay_ns, target_ns, window_q16)

    setattr(plb, "on_ack", on_ack)
    after(sender, "ack", 2000)
    assert seen == [(2, 3500, 1000, 4 * ONE)]
    assert cc.fcwnd_q16 == 2 * ONE
    assert cc.target_delay > 1000


def test_a_frame_that_is_sent_again_takes_the_present_label() -> None:
    sender = swift_sender()
    after(sender, "nack", 0)
    plb = sender.plb
    assert plb is not None
    assert plb.on_ack(2, 3500, 1000, 2 * ONE)
    assert sender._labels is not None
    sender.flow_label = sender._labels.after(plb.moves)
    frame = sender.next_frame(6080)
    assert (frame.packet_id, sender.retransmissions, frame.flow_label) == (0, 1, 884988)


def test_plb_needs_labels_and_a_fresh_object() -> None:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    flow, sink = Flow(0, 0, 1, size=1000), SwiftSink(env, host=b, size=1000)
    plb = PLB()
    with pytest.raises(ValueError, match="route_by_label"):
        SwiftRoCE(env, flow, host=a, mtu=1000, rto=1e-3, cc=Swift(), sink=sink, plb=plb)
    a.flow_labels[0] = FlowLabels(0, 0)
    SwiftRoCE(env, flow, host=a, mtu=1000, rto=1e-3, cc=Swift(), sink=sink, plb=plb)
    a.flow_labels[1] = FlowLabels(0, 1)
    flow, sink = Flow(1, 0, 1, size=1000), SwiftSink(env, host=b, size=1000)
    with pytest.raises(ValueError, match="fresh PLB"):
        SwiftRoCE(env, flow, host=a, mtu=1000, rto=1e-3, cc=Swift(), sink=sink, plb=plb)


# Whole runs. Two hosts of one edge switch send to another pod over four paths.


class Watch:
    """One flow on a fat tree. It notes every frame and reply, and applies the rule once more.

    The second copy of the rule uses fractions and the replies alone, as the text of §10.4 does.
    """

    def __init__(self, net: Network, fid: int, src: int, dst: int, size: int, seed: int) -> None:
        env = net.hosts[src].env
        self.paths = all_shortest_paths(net.graph, src, dst)
        net.route_by_label(fid, self.paths, seed=seed)
        self.cc = Swift(base_target_ns=15_000, hop_ns=0, initial_cwnd=8, ema_alpha=0.5)
        self.plb = PLB(attempt_threshold=3)
        self.sink = SwiftSink(env, host=net.hosts[dst], size=size, rx_service_rate=LINK)
        self.sender = SwiftRoCE(
            env,
            Flow(fid, src, dst, size=size),
            host=net.hosts[src],
            mtu=1000,
            rto=200e-6,
            cc=self.cc,
            sink=self.sink,
            plb=self.plb,
        )

        # Every frame with its time, first byte and label, and every reply's label at both ends.
        self.frames: list[tuple[int, int, int | None]] = []
        self.sent: list[Packet] = []
        self.moved_at: list[int] = []
        self.kinds: list[str] = []
        self.sender.on_frame = self._frame
        self.expected = [0, 0, 0, 0]
        self._put = self.sender.put
        net.hosts[src].senders[fid] = Tap(self._reply)

    def _frame(self, packet: Packet) -> None:
        now = to_ns(self.sender.env.now)
        self.frames.append((now, packet.packet_id, packet.flow_label))
        self.sent.append(packet)

    def _reply(self, reply: Packet) -> None:
        cc, ack = self.cc, reply.ack
        assert ack is not None
        una, window, target = cc.snd_una, Fraction(cc.cwnd_q16, ONE), cc.target_delay
        self._put(reply)
        self.kinds.append(reply.kind)

        if reply.kind != "swift_resource_nack" and una <= ack < self.sender.size:
            packets = -((una - ack) // 1000)
            self.expected[0] += packets
            if cc.smoothed_delay_ns > target * Fraction(66191, 65536):
                self.expected[1] += packets
            if self.expected[0] >= window:
                congested = Fraction(self.expected[1], self.expected[0]) >= Fraction(1, 2)
                self.expected[:3] = [0, 0, self.expected[2] + 1 if congested else 0]
                if self.expected[2] == 3:
                    self.expected[2:] = [0, self.expected[3] + 1]
                    self.moved_at.append(to_ns(self.sender.env.now))
        plb = self.plb
        assert [plb.acked, plb.congested, plb.congested_rounds, plb.moves] == self.expected

    def check(self) -> None:
        """Each frame has the label after the moves so far, and follows the path of that label."""
        sender = self.sender
        assert sender.action.triggered and sender._labels is not None
        routes = {}
        for (time, _, label), packet in zip(self.frames, self.sent, strict=True):
            # A reply is an arrival, which comes before the card's choice in the same nanosecond.
            moves = sum(moved <= time for moved in self.moved_at)
            assert label == packet.flow_label == sender._labels.after(moves)
            visited = [int(str(hop).split("_")[0]) for hop in packet.perhop_time]
            if len(visited) == len(self.paths[0]) - 2:
                path = [sender.flow.src, *visited, sender.flow.dst]
                assert path in self.paths
                assert routes.setdefault(label, path) == path

    def uplink(self, frame: int) -> str:
        """The first switch output of one frame."""
        return next(iter(self.sent[frame].perhop_time))


def fat_tree(buffer_size: int | None = None) -> tuple[nx.Graph, Network]:
    graph = fattree.build(4)
    env = simpy.Environment()
    return graph, Network(env, graph, LINK, delay=seconds(500), buffer_size=buffer_size)


SIZE = 1_000_000


def two_flows(seed: int, buffer_size: int | None = None) -> list[Watch]:
    """Run two flows from one edge switch to two hosts of another pod, over two uplinks."""
    graph, net = fat_tree(buffer_size)
    hosts = sorted(v for v in graph if graph.nodes[v]["type"] == "host")
    flows = [
        Watch(net, 0, hosts[0], hosts[-1], SIZE, seed),
        Watch(net, 1, hosts[1], hosts[-3], SIZE, seed),
    ]
    net.hosts[hosts[0]].env.run()
    for flow in flows:
        flow.check()
        assert flow.sink.bytes_delivered == SIZE
    return flows


def test_only_flows_that_share_an_uplink_move_and_they_end_apart() -> None:
    shared = []
    for seed in range(8):
        one, two = two_flows(seed)
        together = one.uplink(0) == two.uplink(0)
        shared.append(together)
        assert (one.plb.moves + two.plb.moves > 0) == together
        assert one.uplink(-1) != two.uplink(-1)
    assert shared == [False, False, False, False, True, False, True, False]


def test_a_full_queue_loses_frames_and_a_repeat_takes_the_new_label() -> None:
    # Seed 6 sends both flows through one uplink with room for 8 packets.
    repeats = 0
    for flow in two_flows(6, buffer_size=8):
        assert flow.sender.retransmissions > 0
        first: dict[int, int | None] = {}
        for _, psn, label in flow.frames:
            repeats += first.setdefault(psn, label) != label
    assert repeats > 0


def test_a_timeout_neither_moves_the_flow_nor_clears_the_count() -> None:
    # Room for 4 packets loses the repeats as well. `Watch` changes its count only on replies.
    _, flow = two_flows(6, buffer_size=4)
    assert flow.sender.timeouts > 0


def test_without_plb_the_label_and_the_path_stay() -> None:
    graph, net = fat_tree()
    hosts = sorted(v for v in graph if graph.nodes[v]["type"] == "host")
    a, b = hosts[0], hosts[-1]
    env = net.hosts[a].env
    net.route_by_label(0, all_shortest_paths(graph, a, b), seed=5)
    sink = SwiftSink(env, host=net.hosts[b], size=50_000)
    flow = Flow(0, a, b, size=50_000)
    sender = SwiftRoCE(
        env, flow, host=net.hosts[a], mtu=1000, rto=1e-3, cc=Swift(initial_cwnd=8), sink=sink
    )
    frames: list[Packet] = []
    sender.on_frame = frames.append
    env.run()
    assert {f.flow_label for f in frames} == {net.hosts[a].flow_labels[0].after(0)}
    assert len({tuple(f.perhop_time) for f in frames}) == 1


def test_a_move_in_the_nanosecond_of_the_cards_choice_counts_for_the_next_frame() -> None:
    # The card is busy with another packet until 5000 ns, when the reply arrives.
    sender = swift_sender()
    env, card = sender.env, sender.host
    frames: list[int | None] = []
    sender.on_frame = lambda p: frames.append(p.flow_label)
    card.tx.put(Packet(0, 5000, 0, flow_id=9))
    sender.next_psn = 2000
    assert sender._pacer is not None
    sender._pacer.cancel()
    sender._pacer = None

    reply = Packet(0, 64, 0, flow_id=0)
    reply.kind, reply.ack = "swift_ack", 2000
    reply.sent_time, reply.turnaround_ns = seconds(1000), 500
    call_at(env, 5000, sender.put, reply)
    env.run(until=seconds(5001))
    assert frames == [884988]
