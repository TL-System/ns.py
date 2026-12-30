"""Falcon at both ends: the worked cases of the receiver and of a whole flow, then runs on a network.

The numbered cases are sections 1, 2, 9 and 10 of the worked cases that come with the specification,
computed by hand from Falcon 1.2.0. The page stands with each case. The other sections are in
tests/flow/test_falcon.py.
"""

from collections.abc import Callable
from itertools import pairwise
from typing import Any

import networkx as nx
import pytest
import simpy

from ns.collectives.direct import all_to_all
from ns.collectives.exchange import ring_all_reduce
from ns.collectives.message import Message, send
from ns.collectives.rendezvous import Rendezvous, RendezvousCollective
from ns.collectives.runner import Collective
from ns.flow.falcon import Falcon
from ns.flow.flow import Flow
from ns.flow.plb import PLB
from ns.flow.swift import Swift
from ns.host.host import Host
from ns.packet.falcon import FalconReply, FalconRoCE, FalconSink
from ns.packet.packet import Packet
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import SwiftSink
from ns.packet.swift import SwiftRoCE
from ns.port.wire import Wire
from ns.scheduler.pfc import PFC
from ns.topos import fattree
from ns.topos.network import Network
from ns.topos.routing import all_shortest_paths
from ns.utils.recorder import Tap
from ns.utils.schedule import seconds, serialization_ns, to_ns

ONE = 65_536
LINK = 8_000_000_000  # One byte per nanosecond.

# Kind, base, bitmap, OWN, the departure and the arrival of the packet that arrived last, and level.
type Reply = tuple[str, int, int, bool, int, int, int]


# The receiver. 20 packets of 1000 bytes, a window of 8 packets, and an ACK after 1000 ns. The buffer
# serves 100 Gbit/s: 80 ns for each packet.


class Receiver:
    """Packets arrive 5000 ns after their departure. Replies are collected with their times."""

    def __init__(self, base: int = 0, bitmap: int = 0, **options: Any) -> None:
        self.env = simpy.Environment()
        self.sink = FalconSink(
            self.env,
            host=Host(self.env, 100e9),
            size=options.pop("size", 20_000),
            rx_window=8,
            ack_timeout=1e-6,
            **options,
        )
        # What a sender would tell it: the size of a packet and the weight of the average.
        self.sink.mtu, self.sink._weight = 1000, ONE
        self.sink.rx_bytes = 64_000
        self.sink._base, self.sink._bitmap = base, bitmap
        self.sink.bytes_delivered = base * 1000
        self.replies: list[tuple[int, Reply]] = []
        self.sink.out = Tap(self._collect)

    def _collect(self, r: FalconReply) -> None:
        now = to_ns(self.env.now)
        assert r.ack is not None and r.sent_time is not None and r.turnaround_ns is not None
        kind = r.kind.removeprefix("falcon_")
        base = -(-r.ack // 1000)
        row = kind, base, r.bitmap, r.own, to_ns(r.sent_time), now - r.turnaround_ns, r.rx_level
        self.replies.append((now, row))

    def data(self, time: int, psn: int, t1: int, ar: bool = False, er: bool = False) -> None:
        self.env.run(until=seconds(time))
        packet = Packet(seconds(t1), 1000, psn * 1000)
        packet.kind, packet.sent_time = "falcon_data", seconds(t1)
        packet.ack_request, packet.eack_request = ar, er
        self.sink.put(packet)

    @property
    def state(self) -> tuple[int, int, bool, int]:
        """Base, bitmap, OWN, time of the coalescing timer (0 for none)."""
        timer = self.sink._ack_timer
        return (
            self.sink._base,
            self.sink._bitmap,
            self.sink._own,
            0 if timer is None else timer.time_ns,
        )


def reply(
    kind: str, base: int, t1: int, bitmap: int = 0, own: bool = False, level: int = 0
) -> Reply:
    return kind, base, bitmap, own, t1, t1 + 5000, level


# 1. When an ACK leaves (pp. 76-77)


def test_1_with_ar_the_ack_leaves_at_once() -> None:
    rx = Receiver()
    rx.data(5000, 0, 0, ar=True)
    assert rx.state == (1, 0, False, 0)
    assert rx.replies == [(5000, reply("ack", 1, 0))]


def test_1_without_ar_the_timer_starts_once() -> None:
    rx = Receiver()
    rx.data(5000, 0, 0)
    rx.data(5080, 1, 80)
    assert rx.state == (2, 0, False, 6000)
    assert rx.replies == []


def test_1_one_ack_for_both() -> None:
    """At 6000 ns, with the times of the second. The level of 1 is that of a buffer from which nothing
    has been read. In a run both packets have left it by then, and the level is 0."""
    rx = Receiver()
    rx.sink.rx_service_rate = 1_000_000_000
    rx.data(5000, 0, 0)
    rx.data(5080, 1, 80)
    rx.env.run(until=seconds(5999))
    assert rx.replies == []
    rx.env.run()
    assert rx.replies == [(6000, reply("ack", 2, 80, level=1))]
    assert rx.state == (2, 0, False, 0)


def test_1_an_ar_packet_stops_a_timer_that_runs() -> None:
    rx = Receiver()
    rx.data(5000, 0, 0)
    rx.data(5080, 1, 80, ar=True)
    assert rx.state == (2, 0, False, 0)
    assert rx.replies == [(5080, reply("ack", 2, 80, level=1))]
    rx.env.run()
    assert len(rx.replies) == 1


def test_1_the_example_of_6_9_6() -> None:
    """PSN 0 for 300: packet 0 is lost, 1 to 3 arrive (pp. 28-29). The bitmap is 1110b."""
    rx = Receiver()
    rx.data(5080, 1, 80)
    rx.data(5160, 2, 160)
    rx.data(5240, 3, 240, ar=True)
    assert rx.state == (0, 14, False, 0)
    assert rx.replies == [(5240, reply("eack", 0, 240, 14, level=1))]


def test_1_the_missing_packet_closes_the_gap() -> None:
    rx = Receiver(bitmap=14)
    rx.data(15_000, 0, 10_000, ar=True)
    assert rx.state == (4, 0, False, 0)
    assert rx.replies == [(15_000, reply("ack", 4, 10_000))]


def test_1_it_closes_only_the_first_gap() -> None:
    """Of 1, 2 and 4, the base stops at 3, and bit 1 stands for packet 4."""
    rx = Receiver(bitmap=22)
    rx.data(15_000, 0, 10_000, ar=True)
    assert rx.state == (3, 2, False, 0)
    assert rx.replies == [(15_000, reply("eack", 3, 10_000, 2))]


# 2. Packets that it drops (pp. 83-84)


def test_2_a_duplicate_below_the_window() -> None:
    """Its AR is ignored, and the timer sends the ACK. A sender whose ACK was lost gets another."""
    rx = Receiver(base=1)
    rx.data(105_000, 0, 100_000, ar=True)
    assert rx.state == (1, 0, False, 106_000)
    assert rx.replies == []
    rx.env.run()
    assert rx.replies == [(106_000, reply("ack", 1, 100_000))]


def test_2_a_probe_that_is_a_duplicate() -> None:
    """ER asks for an EACK at once (p. 31), here with an empty bitmap."""
    rx = Receiver(base=1)
    rx.data(105_000, 0, 100_000, ar=True, er=True)
    assert rx.state == (1, 0, False, 0)
    assert rx.replies == [(105_000, reply("eack", 1, 100_000))]


def test_2_a_probe_that_arrives_for_the_first_time() -> None:
    rx = Receiver()
    rx.data(5000, 0, 0, ar=True, er=True)
    assert rx.state == (1, 0, False, 0)
    assert rx.replies == [(5000, reply("eack", 1, 0))]


def test_2_a_duplicate_inside_the_window() -> None:
    rx = Receiver(bitmap=14)
    rx.data(5000, 2, 0, ar=True)
    assert rx.state == (0, 14, False, 6000)
    assert rx.replies == []
    assert rx.sink.used_packets == 0


def test_2_the_edge_of_the_window() -> None:
    """A window of 8 packets: 7 is inside, 8 is outside."""
    rx = Receiver()
    rx.data(5000, 7, 0, ar=True)
    assert rx.state == (0, 128, False, 0)
    assert rx.replies == [(5000, reply("eack", 0, 0, 128))]
    rx = Receiver()
    rx.data(5000, 8, 0, ar=True)
    assert rx.state == (0, 0, True, 6000)
    assert rx.replies == []


def test_2_own_makes_the_next_ack_an_eack_and_is_cleared() -> None:
    rx = Receiver()
    rx.data(5000, 8, 0)
    rx.env.run()
    assert rx.replies == [(6000, reply("eack", 0, 0, own=True))]
    assert rx.state == (0, 0, False, 0)


def test_2_a_full_buffer() -> None:
    """Room for 2 packets. Packet 2 lies in the window: a NACK leaves at once, with the level 31. It is
    not marked, and the timer of packet 0 runs on."""
    rx = Receiver(rx_packets=2)
    refused: list[int] = []
    collect = rx.sink.out
    rx.sink.out = Tap(lambda r: (refused.append(r.packet_id), collect.put(r)))
    rx.data(5000, 0, 0)
    rx.data(5010, 1, 10)
    rx.data(5020, 2, 20, ar=True)
    assert rx.state == (2, 0, False, 6000)
    assert rx.sink._queue[0][0] == 5080
    assert rx.replies == [(5020, reply("nack", 2, 20, level=31))]
    assert refused == [2000]


def test_2_room_again() -> None:
    """After packet 0 has left the buffer. Packet 1 leaves it 80 ns later."""
    rx = Receiver(rx_packets=2)
    rx.data(5000, 0, 0)
    rx.data(5010, 1, 10)
    rx.data(5090, 2, 90)
    assert rx.state == (3, 0, False, 6000)
    assert [finish for finish, _ in rx.sink._queue] == [5160, 5240]
    assert rx.replies == []


def test_2_sizes_of_the_replies() -> None:
    """In Falcon 32, 72 and 40 bytes (Figures 22 to 24), and with Ethernet, IPv6 and UDP."""
    for overhead, expected in ((0, [32, 72, 40]), (62, [94, 134, 102])):
        sizes: list[float] = []
        for bitmap, rx_packets in ((0, 64), (14, 64), (0, 1)):
            rx = Receiver(bitmap=bitmap, rx_packets=rx_packets, overhead=overhead)
            rx.sink.out = Tap(lambda r, sizes=sizes: sizes.append(r.size))
            if rx_packets == 1:
                rx.data(4990, 5, 0)
                rx.data(5000, 4, 0)
            else:
                rx.data(5000, 4 if bitmap else 0, 0, ar=True)
        assert sizes == expected


# 9. A whole flow with one loss, and 10. what is refused


class Pair:
    """Two hosts with links of 100 Gbit/s and a wire of `delay` ns each way. `lose` picks packets by
    their number and the copy, from 0 on."""

    def __init__(
        self,
        packets: int,
        lose: Callable[[int, int], bool] = lambda _psn, _copy: False,
        *,
        delay: int = 4920,
        instant_replies: bool = False,
        rto: float = 1e-4,
        sink: dict[str, Any] | None = None,
        **options: Any,
    ) -> None:
        self.env = env = simpy.Environment()
        a, b = Host(env, 100e9), Host(env, 1e15 if instant_replies else 100e9)
        there = Wire(env, seconds(delay), origin=a.origin)
        back_wire = Wire(env, seconds(4999 if instant_replies else delay), origin=b.origin)
        a.out, b.out, there.out, back_wire.out = Tap(self._data), Tap(self._reply), b, a
        self.a, self.b, self.there, self.back, self.lose = a, b, there, back_wire, lose

        # What left the hosts: (start, number, AR, ER), and (start, kind, base, bitmap).
        self.frames: list[tuple[int, int, bool, bool]] = []
        self.replies: list[tuple[int, str, int, int]] = []
        self.sizes: dict[int, float] = {}
        self.lose_reply: Callable[[int], bool] = lambda _: False

        settings: dict[str, Any] = {
            "base_target_ns": 10_000,
            "hop_ns": 0,
            "min_cwnd": 0.01,
            "max_cwnd": 64,
            "ema_alpha": 1,
            "initial_fcwnd": 8,
            "initial_ncwnd": 16,
            "recovery": "distance",
            "ooo_threshold": 1,
            "min_tlp_ns": 5_000,
            "ack_request_log2": 2,
        }
        self.cc = Falcon(**settings | options)
        size = packets * 1000
        receive: dict[str, Any] = {"rx_window": 8, "ack_timeout": 1e-6, "overhead": 0} | (
            sink or {}
        )
        self.sink = FalconSink(env, host=b, size=size, **receive)
        flow = Flow(0, 0, 1, size=size)
        self.sender = FalconRoCE(env, flow, host=a, mtu=1000, rto=rto, cc=self.cc, sink=self.sink)

    def _data(self, p: Packet) -> None:
        psn = p.packet_id // 1000
        copy = sum(row[1] == psn for row in self.frames)
        assert p.sent_time is not None
        self.frames.append((to_ns(p.sent_time), psn, p.ack_request, p.eack_request))
        if not self.lose(psn, copy):
            self.there.put(p)

    def _reply(self, r: FalconReply) -> None:
        n = len(self.replies)
        assert r.ack is not None
        start = to_ns(self.env.now) - serialization_ns(int(r.size), self.b.rate)
        self.replies.append((start, r.kind.removeprefix("falcon_"), -(-r.ack // 1000), r.bitmap))
        if not self.lose_reply(n):
            self.back.put(r)

    def run(self) -> FalconRoCE:
        self.env.run()
        assert self.sender.action.triggered
        return self.sender


def test_9_a_whole_flow_with_one_loss() -> None:
    """4 packets, threshold 1. They leave at 0, 80, 160 and 240, and each way takes 5000 ns: for the
    data 80 on the link and 4920 on the wire. Packet 1 is lost."""

    # Replies take 1 ns on the link and 4999 on the wire.
    pair = Pair(4, lambda psn, copy: psn == 1 and copy == 0, instant_replies=True)
    window = pair.sender._window
    pair.env.run(until=seconds(241))
    assert [p.sent_ns for p in window.packets] == [0, 80, 160, 240]
    assert (window.base, pair.cc.fcwnd_q16, pair.sender.waiting) == (0, 524_288, False)

    # The receiver has 0, 2 and 3. The sender hears of it at 10240: `fcwnd = 8 + 3/8`, then half.
    pair.env.run(until=seconds(10_241))
    assert (window.base, len(window.packets), pair.cc.fcwnd_q16) == (1, 3, 274_432)

    # Packet 1 leaves again at 10240, without AR. Its copy arrives at 15240, and the timer sends the
    # last ACK at 16240.
    sender = pair.run()
    assert pair.frames == [
        (0, 0, False, False),
        (80, 1, False, False),
        (160, 2, False, False),
        (240, 3, True, False),
        (10_240, 1, False, False),
    ]
    assert [row[1:] for row in pair.replies] == [("eack", 1, 6), ("ack", 4, 0)]
    assert [row[0] for row in pair.replies] == [5240, 16_240]

    # At 21240 the flow is complete.
    assert to_ns(pair.env.now) == 21_240
    assert sender.action.value is True
    assert (sender.snd_una, pair.cc.fcwnd_q16) == (4000, 274_432)
    assert (sender.retransmissions, sender.timeouts, sender.early_retransmissions) == (1, 0, 1)


def test_10_what_the_receiver_refuses() -> None:
    rx = Receiver()
    with pytest.raises(ValueError, match="frame"):
        rx.data(5000, 20, 0)
    packet = Packet(0, 999, 0)
    packet.kind, packet.sent_time = "falcon_data", 0
    with pytest.raises(ValueError, match="frame"):
        rx.sink.put(packet)


def test_10_a_reply_for_packets_that_never_left() -> None:
    pair = Pair(4)
    pair.env.run(until=seconds(100))
    r = FalconReply(0, 94, 0)
    r.kind, r.ack, r.sent_time, r.turnaround_ns = "falcon_ack", 4000, 0, 0
    with pytest.raises(ValueError, match="never left"):
        pair.sender.put(r)


def test_10_settings_that_do_not_fit() -> None:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    flow = Flow(0, 0, 1, size=9000)

    def build(
        cc: Any = None,
        sink: Any = None,
        sender: Any = FalconRoCE,
        rto: float = 1e-4,
        **options: Any,
    ) -> None:
        cc = cc or Falcon()
        sink = sink or FalconSink(env, host=b, size=9000)
        sender(env, flow, host=a, mtu=1000, rto=rto, cc=cc, sink=sink, **options)

    with pytest.raises(ValueError, match="rx_window"):
        FalconSink(env, host=b, size=9000, rx_window=513)
    with pytest.raises(ValueError, match="ack_timeout"):
        FalconSink(env, host=b, size=9000, ack_timeout=0)
    with pytest.raises(ValueError, match="rto"):
        build(rto=0)
    with pytest.raises(ValueError, match="Falcon"):
        build(cc=Swift())
    with pytest.raises(ValueError, match="Falcon"):
        build(sink=SwiftSink(env, host=b, size=9000))
    with pytest.raises(ValueError, match="FalconRoCE"):
        build(sender=SwiftRoCE)
    with pytest.raises(ValueError, match="FalconRoCE"):
        build(sender=SwiftRoCE, cc=Swift())
    with pytest.raises(ValueError, match="route_by_label"):
        build(plb=PLB())


# More runs of one pair, with the losses that the specification describes


@pytest.mark.parametrize("recovery", ["distance", "rack_tlp"])
def test_a_repetition_that_is_lost_too(recovery: str) -> None:
    """The window is cut for the first loss only. The third copy arrives."""
    pair = Pair(
        40, lambda psn, copy: psn == 3 and copy < 2, recovery=recovery, sink={"rx_window": 512}
    )
    sender = pair.run()
    assert [row[1] for row in pair.frames].count(3) == 3
    assert sender.retransmissions == 2
    assert sender.action.value is True


def test_the_last_packet_is_lost() -> None:
    """With RACK a probe repeats it. With the distance rule only the timeout does."""
    for recovery, timeouts, early in (("rack_tlp", 0, 1), ("distance", 1, 0)):
        pair = Pair(4, lambda psn, copy: psn == 3 and copy == 0, recovery=recovery)
        sender = pair.run()
        assert (sender.timeouts, sender.early_retransmissions) == (timeouts, early)
        last = pair.frames[-1]
        assert last[1:] == (3, True, recovery == "rack_tlp")
        if recovery == "rack_tlp":
            # The answer to the probe is an EACK, although nothing is missing.
            assert pair.replies[-1][1:] == ("eack", 4, 0)


def test_the_last_ack_is_lost() -> None:
    """The probe is a duplicate at the receiver, which answers it at once."""
    pair = Pair(4, recovery="rack_tlp")
    # The first ACK is that of packet 3. Give the sender a round trip with an earlier one.
    pair.cc.has_sample, pair.cc.smoothed_rtt_ns = True, 10_000
    pair.sender._window.tlp_pto_ns = 20_000
    pair.lose_reply = lambda n: n == 0
    sender = pair.run()
    assert (sender.retransmissions, sender.timeouts) == (1, 0)
    # The last packet left at 240, so the probe leaves at 20240.
    assert pair.frames[-1] == (20_240, 0, True, True)


def test_a_packet_that_was_only_late_is_not_sent_again() -> None:
    """Packet 1 is found lost while the windows are closed. Its ACK comes first."""
    pair = Pair(4)
    pair.env.run(until=seconds(300))
    window, sender = pair.sender._window, pair.sender
    pair.a.pause(0)
    window._lose("early", lambda psn, _: psn == 1, 300)
    sender._settle(300)
    assert sender.waiting
    pair.env.run(until=seconds(12_000))
    assert sender.action.value is True
    assert not sender.waiting
    assert sender.retransmissions == 0


def test_a_maximum_ends_the_flow() -> None:
    pair = Pair(4, lambda psn, _: psn == 0, max_early_retransmissions=2, max_timeouts=2)
    sender = pair.run()
    assert sender.action.value is False
    assert sender.exhausted
    # One early retransmission and two timeouts at most. Nothing is left in the queue of events.
    assert 2 <= sender.retransmissions <= 4
    assert not sender.waiting


def test_drops_beyond_the_window_of_the_receiver() -> None:
    """A receiver's window of 2 against 8 at the sender. The bit OWN tells the sender."""
    pair = Pair(12, lambda psn, copy: psn == 0 and copy == 0, sink={"rx_window": 2})
    owns: list[bool] = []
    put = pair.sender.put
    pair.a.senders[0] = Tap(lambda r: (owns.append(r.own), put(r)))
    sender = pair.run()
    assert any(owns)
    assert sender.action.value is True
    assert sender.timeouts == 0


def test_a_slow_receiver_refuses_packets() -> None:
    """The NACKs cut `ncwnd`. A refused packet is repeated by RACK, a probe or its timeout."""
    pair = Pair(
        60,
        recovery="rack_tlp",
        initial_fcwnd=32,
        initial_ncwnd=32,
        sink={"rx_window": 512, "rx_packets": 4, "rx_service_rate": 10e9},
    )
    sender = pair.run()
    kinds = [row[1] for row in pair.replies]
    assert kinds.count("nack") > 0
    assert pair.cc.ncwnd_q16 < 32 * ONE
    assert sender.action.value is True
    assert pair.sink.bytes_delivered == 60_000


def test_a_window_below_one_packet_leaves_a_gap() -> None:
    """The target is far below the delay, so the window falls to 0.25: one packet in four round
    trips."""
    pair = Pair(
        12, base_target_ns=1, beta=1, min_cwnd=0.25, initial_fcwnd=0.25, recovery="rack_tlp"
    )
    pair.run()
    starts = [row[0] for row in pair.frames]
    assert all(row[2] for row in pair.frames)
    gaps = [b - a for a, b in pairwise(starts[1:])]
    # A round trip: 80 for the packet, 3 for the ACK, and twice 4920.
    assert set(gaps) == {4 * 9923}
    assert len(starts) == 12


def test_the_turnaround_starts_at_the_last_arrival() -> None:
    """The coalescing timer holds an ACK for 1000 ns. This wait is not part of the delay."""
    pair = Pair(2, ack_request_log2=15, ack_request_cwnd=0, tx_window=1)
    pair.run()
    # Packet 0 has no AR: its ACK leaves 1000 ns after it arrived.
    assert pair.frames[0][2] is False
    assert pair.cc.smoothed_rtt_ns - pair.cc.smoothed_delay_ns == 1000


def test_the_turnaround_ends_when_the_ack_leaves() -> None:
    """The card of the receiver sends another frame first, from 4999 to 5399 ns. The packet has AR and
    arrives at 5000."""
    pair = Pair(2, tx_window=1, ack_request_cwnd=64)
    pair.env.run(until=seconds(4999))
    pair.back.out = Tap(lambda p: pair.a.put(p) if p.flow_id == 0 else None)
    pair.b.out = Tap(lambda p: pair.back.put(p))
    pair.b.tx.put(Packet(0, 5000, 0, flow_id=9))
    pair.env.run(until=seconds(11_000))
    assert pair.cc.smoothed_rtt_ns - pair.cc.smoothed_delay_ns == 5399 - 5000


# Runs on a network


def star(hosts: int, **options: Any) -> Network:
    graph = nx.star_graph(["s", *range(hosts)])
    nx.set_node_attributes(graph, {v: "switch" if v == "s" else "host" for v in graph}, "type")
    return Network(simpy.Environment(), graph, LINK, delay=1e-6, **options)


def connect(flow: Flow, src: Host, dst: Host, plb: PLB | None = None, **options: Any) -> FalconRoCE:
    assert flow.size is not None
    sink = FalconSink(dst.env, host=dst, size=int(flow.size))
    settings: dict[str, Any] = {"base_target_ns": 8_000}
    cc = Falcon(**settings | options)
    return FalconRoCE(src.env, flow, host=src, mtu=1000, rto=200e-6, cc=cc, sink=sink, plb=plb)


@pytest.mark.parametrize("recovery", ["rack_tlp", "distance"])
def test_an_incast_with_a_short_queue(recovery: str) -> None:
    net = star(5, waiting_limit=12)
    env = net.hosts[0].env
    senders = []
    for i in range(4):
        net.route(i, [i, "s", 4])
        flow = Flow(i, i, 4, size=150_300)
        senders.append(connect(flow, net.hosts[i], net.hosts[4], recovery=recovery))
    env.run()
    assert all(s.action.value for s in senders)
    assert sum(s.retransmissions for s in senders) > 0
    assert any(s.early_retransmissions for s in senders)
    if recovery == "rack_tlp":
        # The distance rule cannot see the last packets of a burst, and needs the timeout.
        assert sum(s.timeouts for s in senders) == 0
    # The packets themselves take 601.2 us on the last link.
    assert env.now < 1.6 * 601.2e-6


def tcp(*_: Any) -> Any:
    raise AssertionError


def pair(flow: Flow, src: Host, dst: Host) -> tuple[RoCEPacketGenerator, Any]:
    sender = connect(flow, src, dst)
    return sender, dst.receivers[flow.fid]


def test_a_stage_of_a_collective_waits_for_the_one_before_it() -> None:
    """Both senders exist from the start. The second one sends its first packet when it may, and no
    timer of it runs before that."""
    net = star(3)
    env = net.hosts[0].env
    messages: list[Message] = []
    after = send(messages, 0, 1, range(40_000))
    send(messages, 1, 2, range(40_000), after)
    job = Collective(net, messages, [0, 1, 2], tcp, roce=pair)
    env.run(until=5e-6)
    waiting = next(iter(net.hosts[1].senders.values()))
    assert (waiting.next_psn, waiting.timer) == (0, None)
    env.run()
    assert job.done.triggered
    assert job.started[1] == job.received[0].value
    assert to_ns(waiting._window.last_activity_ns / 1e9) > to_ns(job.started[1])
    assert waiting.retransmissions == 0


@pytest.mark.parametrize("queue", [0, 8])
def test_collectives(queue: int) -> None:
    """A ring all-reduce and an all-to-all, also over a queue that drops packets."""
    for messages in (ring_all_reduce(4, 80_000), all_to_all(4, 80_000)):
        net = star(4, waiting_limit=queue)
        job = Collective(net, messages, [0, 1, 2, 3], tcp, roce=pair)
        net.hosts[0].env.run()
        assert job.done.triggered


def test_a_collective_with_pfc() -> None:
    net = star(4, pfc=PFC(20_000, 10_000, 100_000))
    job = Collective(net, all_to_all(4, 80_000), [0, 1, 2, 3], tcp, roce=pair)
    net.hosts[0].env.run()
    assert job.done.triggered


def test_clear_to_send() -> None:
    net = star(4)
    job = RendezvousCollective(
        net,
        all_to_all(4, 80_000),
        [0, 1, 2, 3],
        tcp,
        roce=pair,
        rendezvous=Rendezvous(slots=2, chunk_bytes=8_000),
    )
    net.hosts[0].env.run()
    assert job.done.triggered


def test_plb_moves_a_flow_off_a_shared_uplink() -> None:
    """Two flows start on one uplink, and then each has its own. Packets on the new path overtake some
    on the old one, which costs a few early retransmissions at most."""
    env = simpy.Environment()
    graph = fattree.build(4)
    net = Network(env, graph, LINK, delay=500e-9)
    hosts: list[Any] = sorted(v for v in graph if graph.nodes[v]["type"] == "host")
    senders = []
    for i, dst in enumerate((hosts[-1], hosts[-3])):
        net.route_by_label(i, all_shortest_paths(graph, hosts[i], dst), seed=4)
        flow = Flow(i, hosts[i], dst, size=1_000_000)
        options = {"base_target_ns": 15_000, "hop_ns": 0, "initial_fcwnd": 8, "ema_alpha": 0.5}
        plb = PLB(attempt_threshold=3)
        senders.append(connect(flow, net.hosts[hosts[i]], net.hosts[dst], plb, **options))
    first = [s.flow_label for s in senders]
    env.run()
    assert all(s.action.value for s in senders)
    assert [s.flow_label for s in senders] != first
    assert sum(s.retransmissions for s in senders) < 20
    # One link needs 2 ms for both flows.
    assert env.now < 1.5e-3


@pytest.mark.parametrize("routing", ["spray", "adaptive"])
def test_a_sprayed_flow_is_not_repeated_in_vain(routing: str) -> None:
    """Falcon accepts packets that overtake each other."""
    env = simpy.Environment()
    graph = fattree.build(4)
    net = Network(env, graph, LINK, delay=1e-6, adaptive=routing == "adaptive")
    hosts: list[Any] = list(net.hosts)
    a, b = hosts[0], hosts[-1]
    paths = all_shortest_paths(graph, a, b)
    if routing == "spray":
        net.spray(0, paths, seed=1)
    else:
        net.route_adaptive(0, paths, seed=1)
    sender = connect(Flow(0, a, b, size=500_000), net.hosts[a], net.hosts[b])
    env.run()
    assert sender.action.value is True
    assert sender.retransmissions == 0


def test_ties_do_not_depend_on_the_order_of_creation() -> None:
    """A packet and the timer of the same nanosecond: the reply comes first, and nothing is repeated."""
    # The only ACK arrives at 80 + 4920 + 5 + 4920 = 9925 ns or so. The timeout is set to that time.
    probe = Pair(1, recovery="distance", initial_fcwnd=1)
    probe.run()
    arrival = to_ns(probe.env.now)
    pair = Pair(1, recovery="distance", initial_fcwnd=1, rto=seconds(arrival))
    assert pair.run().retransmissions == 0
    pair = Pair(1, recovery="distance", initial_fcwnd=1, rto=seconds(arrival - 1))
    assert pair.run().timeouts == 1
