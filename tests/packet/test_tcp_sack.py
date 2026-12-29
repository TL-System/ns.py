"""Whole runs of TCP with SACK, checked against what RFC 2018 and RFC 6675 say of the packets."""

from random import Random

import networkx as nx
import pytest
import simpy

from ns.collectives import all_to_all
from ns.collectives.runner import Collective
from ns.flow.cc import TCPReno
from ns.flow.cubic import TCPCubic
from ns.flow.dctcp import DCTCP
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.tcp_sack import SackSink, SackTCP
from ns.port.wire import Wire
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer
from ns.topos.network import Network
from ns.utils.schedule import Origin, call_at, to_ns

SECOND = 1_000_000_000
CONTROLLERS = [TCPReno, TCPCubic, DCTCP]


class Path:
    """Two hosts of 8 Gbit/s, 10 us apart. A segment of 1,000 bytes takes 1 us to send.

    `lose` names packets to lose on the way: (first byte, how many times before) for data, and the
    count of ACKs for ACKs. A port of 1 Gbit/s with room for `room` packets, or with the capacity
    and marks of `ecn`, can stand between the wire and the receiver.
    """

    def __init__(self, cc, size, *, lose=(), lose_acks=(), room=None, ecn=None):
        self.env = env = simpy.Environment()
        self.a, self.b = [Host(env, 8e9, origin=Origin(i), process_count=2) for i in (0, 1)]
        self.lose, self.lose_acks = set(lose), set(lose_acks)
        self.data: list[tuple[int, int, int, bool]] = []
        self.acks: list[tuple[int, Packet]] = []
        self.heard: list[tuple[int, Packet]] = []
        self.attempts: dict[int, int] = {}

        self.sink = SackSink(env, host=self.b)
        self.b.receivers[0] = self.sink
        self.sender = SackTCP(env, Flow(0, "a", "b", size=size), cc, host=self.a)

        there, back = Wire(env, lambda: 10e-6), Wire(env, lambda: 10e-6)
        there.out, back.out = self.b, Tap(self._heard)
        self.port = None
        if room or ecn:
            self.port = there.out = FIFOServer(env, 1e9, waiting_limit=room or 0, ecn=ecn)
            self.port.out = self.b
        self.a.out = Tap(lambda p: self._sent(p, there))
        self.b.out = Tap(lambda p: self._replied(p, back))

    def _sent(self, packet, wire):
        seq = packet.packet_id
        times = self.attempts.get(seq, 0)
        self.attempts[seq] = times + 1
        lost = (seq, times) in self.lose
        self.data.append((to_ns(self.env.now), seq, int(packet.size), lost))
        if not lost:
            wire.put(packet)

    def _replied(self, packet, wire):
        self.acks.append((to_ns(self.env.now), packet))
        if len(self.acks) - 1 not in self.lose_acks:
            wire.put(packet)

    def _heard(self, packet):
        self.heard.append((to_ns(self.env.now), packet))
        self.a.put(packet)

    def run(self):
        self.env.run(until=400)
        assert self.sink.bytes_delivered == self.sender.last_ack == self.sender.flow.size
        return self


class Tap:
    def __init__(self, put):
        self.put = put


def resent(path):
    """The (first byte, size) of each segment whose bytes were sent before."""
    top, again = 0, []
    for _, seq, size, _ in path.data:
        if seq < top:
            # Never old and new bytes in one segment.
            assert seq + size <= top
            again.append((seq, size))
        else:
            assert seq == top
            top += size
    return again


def watch(path):
    """Check the scoreboard and the segments of every step of the sender."""
    rules, act = path.sender.rules, path.sender._act

    def checked(sent):
        # The scoreboard: separate ascending ranges beyond SND.UNA and up to SND.NXT.
        edges = [edge for block in rules.sacked for edge in block]
        assert edges == sorted(set(edges))
        if edges:
            assert rules.una < edges[0] and edges[-1] <= rules.nxt
        assert 0 <= rules.limited <= rules.nxt - rules.una

        # No byte that the receiver has reported is sent again.
        for start, count, _ in sent:
            assert start >= rules.una
            assert not any(a < start + count and start < b for a, b in rules.sacked)
        act(sent)

    path.sender._act = checked


@pytest.mark.parametrize("cc_class", CONTROLLERS)
def test_only_the_lost_segments_are_sent_again(cc_class):
    # Four losses in one window of 20 segments. A sender without SACK needs a round trip for each.
    lose = [(5000, 0), (8000, 0), (9000, 0), (12000, 0)]
    path = Path(cc_class(mss=1000, cwnd=20000), 100_000, lose=lose).run()
    assert resent(path) == [(5000, 1000), (8000, 1000), (9000, 1000), (12000, 1000)]

    # All of them within the round trip after the first duplicate ACK.
    first_block = next(now for now, ack in path.heard if ack.sack_blocks)
    last_resent = max(now for now, seq, *_ in path.data if path.attempts[seq] > 1)
    assert last_resent - first_block < 22_000


def test_acks_report_the_blocks_and_grow_with_them():
    path = Path(TCPReno(mss=1000, cwnd=10000), 10_000, lose=[(1000, 0), (3000, 0)]).run()
    seen = [(ack.ack, ack.sack_blocks, ack.size) for _, ack in path.acks]
    assert seen[:4] == [
        (1000, (), 40),
        (1000, ((2000, 3000),), 52),
        (1000, ((4000, 5000), (2000, 3000)), 60),
        (1000, ((4000, 6000), (2000, 3000)), 60),
    ]
    assert seen[-1] == (10000, (), 40)

    # An ACK carries no mark to Reno, and echoes when its segment was sent.
    assert not any(ack.ece for _, ack in path.acks)


def test_a_lost_retransmission_waits_for_the_timer():
    path = Path(TCPReno(mss=1000, cwnd=10000), 60_000, lose=[(2000, 0), (2000, 1)]).run()
    times = [now for now, seq, *_ in path.data if seq == 2000]
    assert len(times) == 3
    # The third duplicate ACK starts the recovery, and the timer with it. A segment takes 1 us to
    # leave the host.
    third = [now for now, ack in path.heard if ack.sack_blocks][2]
    assert times[2] == third + SECOND + 1000
    # The recovery went on with new data, and nothing else is sent again before the timeout.
    before = [seq for now, seq, *_ in path.data if times[1] < now < times[2]]
    assert before == sorted(before)
    assert before
    # Two ACKs had raised the window to 12,000. The recovery halves it, and so does the timeout,
    # which counts no more than a window as being in the network.
    assert path.sender.rules.control.cc.ssthresh == 3000


def test_a_lost_tail_waits_for_the_timer():
    # Nothing arrives after the last segment, so no ACK can report its loss.
    path = Path(TCPReno(mss=1000, cwnd=10000), 10_000, lose=[(9000, 0)]).run()
    assert resent(path) == [(9000, 1000)]
    assert path.data[-1][0] > SECOND


def test_the_rescue_segment_repairs_a_lost_tail_in_a_recovery():
    path = Path(TCPReno(mss=1000, cwnd=10000), 10_000, lose=[(2000, 0), (9000, 0)]).run()
    assert resent(path) == [(2000, 1000), (9000, 1000)]
    assert path.data[-1][0] < SECOND


def test_lost_acks_do_not_matter_while_later_ones_arrive():
    lose = [(2000, 0), (5000, 0)]
    path = Path(TCPReno(mss=1000, cwnd=10000), 60_000, lose=lose, lose_acks=[1, 2, 3, 4]).run()
    assert resent(path) == [(2000, 1000), (5000, 1000)]


def test_three_duplicates_and_limited_transmit():
    path = Path(TCPReno(mss=1000, cwnd=5000), 60_000, lose=[(0, 0)]).run()
    # The first two duplicates each release a new segment, the third the lost one. Two segments
    # above the hole are not yet enough: more than 2,000 bytes must have arrived.
    assert [seq for _, seq, *_ in path.data[5:8]] == [5000, 6000, 0]


@pytest.mark.parametrize("cc_class", CONTROLLERS)
def test_a_full_queue(cc_class):
    path = Path(cc_class(mss=1000, cwnd=2000), 200_000, room=8)
    watch(path)
    path.run()
    assert path.port is not None
    assert path.port.packets_dropped > 0
    assert resent(path)


def test_dctcp_cuts_once_for_marks_and_a_loss_of_one_window():
    # Everything that has to wait is marked, and the 20th segment is lost.
    step = ECNRamp(1000, 1000, 1, 100_000)
    path = Path(DCTCP(mss=1000, cwnd=20000), 60_000, lose=[(19000, 0)], ecn=step)
    windows = []
    rules = path.sender.rules
    enter = rules.enter

    def note(now_ns):
        before = rules.control.window
        sent = enter(now_ns)
        windows.append((before, rules.control.window))
        return sent

    rules.enter = note
    path.run()
    assert len(windows) == 1
    before, after = windows[0]
    assert after == before < 20000


def test_dctcp_timeout_uses_the_window_that_grew_after_a_mark():
    env = simpy.Environment()
    graph = nx.path_graph(["a", "s", "b"])
    graph.add_node("s", type="switch")
    graph.add_nodes_from(["a", "b"], type="host")
    ecn = ECNRamp(50_000, 50_000, 1, 100_000)
    net = Network(env, graph, rate=8e9, delay=5e-6, ecn=ecn)
    net.route(0, ["a", "s", "b"])
    a, b = net.hosts["a"], net.hosts["b"]
    b.receivers[0] = sink = SackSink(env, host=b)
    cc = DCTCP(mss=1000, cwnd=20_000, ssthresh=20_000)
    sender = SackTCP(env, Flow(0, "a", "b", size=80_000), cc, host=a)

    # Mark the first segment and lose both the segment at 11,000 and its first repair.
    port = net.ports["s", "b"]
    wire = port.out
    lost = 0

    def forward(packet: Packet):
        nonlocal lost
        if packet.packet_id == 0:
            packet.ce = True
        if packet.packet_id == 11_000 and lost < 2:
            lost += 1
            return
        wire.put(packet)

    port.out = Tap(forward)
    env.run(until=1)  # Just before the retransmission timer expires.
    rules = sender.rules
    assert lost == 2
    assert (rules.mode, rules.una, rules.marked) == ("recovery", 11_000, 20_000)
    assert rules.nxt - rules.una == 69_000
    # The mark halved the window, then ten unmarked ACKs grew it by one segment.
    assert (cc.cwnd, cc.ssthresh) == (11_000, 10_000)

    env.run()
    assert cc.ssthresh == 5500
    assert sink.bytes_delivered == sender.last_ack == 80_000


def test_an_ack_at_the_nanosecond_of_the_expiry_comes_first():
    env = simpy.Environment()
    host = Host(env, 8e9, origin=Origin(0), process_count=2)
    sent = []
    host.out = Tap(lambda p: sent.append((to_ns(env.now), p.packet_id)))
    sender = SackTCP(env, Flow(0, "a", "b", size=2000), TCPReno(mss=1000, cwnd=2000), host=host)

    ack = Packet(0, 40, 0, flow_id=0)
    ack.ack, ack.sent_time = 1000, 0
    call_at(env, SECOND, sender.put, ack)
    env.run(until=1.5)
    assert sent == [(1000, 0), (2000, 1000)]
    # The sample of 1 s gives a timeout of 1 s + 4 * 0.5 s from now on.
    assert sender.rules.timer_ns == 4 * SECOND


def test_two_flows_with_equal_times_keep_the_order_of_their_hosts():
    """Everything happens twice at the same nanoseconds. The packets are the same for both."""
    runs = []
    for order in ((0, 1), (1, 0)):
        env = simpy.Environment()
        sent = []
        for number in order:
            a, b = [Host(env, 8e9, origin=Origin(number + 2 * i), process_count=4) for i in (0, 1)]
            sink = SackSink(env, host=b)
            b.receivers[number] = sink
            cc = TCPReno(mss=1000, cwnd=8000)
            SackTCP(env, Flow(number, "a", "b", size=20_000), cc, host=a)
            lost = iter([False, True])

            def forward(packet, b=b, lost=lost, env=env, sent=sent):
                sent.append((to_ns(env.now), packet.flow_id, packet.packet_id, packet.uid))
                if not next(lost, False):
                    b.put(packet)

            a.out, b.out = Tap(forward), a
        env.run()
        runs.append(sent)
    assert runs[0] == runs[1]
    assert [row[1] for row in runs[0][:4]] == [0, 1, 0, 1]


@pytest.mark.parametrize("cc_class", CONTROLLERS)
@pytest.mark.parametrize("seed", range(20))
def test_random_losses(cc_class, seed):
    """Whatever is lost, all bytes arrive, and the sender keeps the rules at every step."""
    rng = Random(seed)
    size = rng.randint(1, 80_000)
    segments = range(0, size, 1000)
    lose = [(seq, i) for seq in segments for i in range(3) if rng.random() < 0.15]
    lose_acks = [i for i in range(300) if rng.random() < 0.1]
    cc = cc_class(mss=1000, cwnd=rng.randint(1, 20) * 1000)
    room = rng.choice([None, 6, 30])
    ecn = ECNRamp(3000, 3000, 1, room * 1000) if room is not None and cc_class is DCTCP else None
    path = Path(cc, size, lose=lose, lose_acks=lose_acks, room=None if ecn else room, ecn=ecn)
    watch(path)
    path.run()
    resent(path)


def test_a_collective_can_use_it():
    env = simpy.Environment()
    graph = nx.star_graph(["switch", "a", "b", "c", "d"])
    graph.add_node("switch", type="switch")
    graph.add_nodes_from("abcd", type="host")
    net = Network(env, graph, rate=8e9, delay=1e-6, buffer_size=4)
    sinks = []

    def tcp(flow, src, dst):
        sinks.append(SackSink(env, host=dst))
        return SackTCP(env, flow, TCPReno(mss=1000, cwnd=8000), host=src), sinks[-1]

    run = Collective(net, all_to_all(4, 80_000), ["a", "b", "c", "d"], tcp=tcp)
    env.run()
    assert run.done.processed
    assert sum(sink.bytes_delivered for sink in sinks) == 4 * 60_000
    # Three flows share each link to a host, and some of their packets are lost.
    assert any(not isinstance(p, Host) and p.packets_dropped for p in net.ports.values())


def test_wrong_flows_are_refused():
    env = simpy.Environment()
    for flow in (
        Flow(0, "a", "b"),
        Flow(0, "a", "b", size=1000, finish_time=1),
        Flow(0, "a", "b", size=1000, arrival_dist=lambda: 1),
    ):
        host = Host(env, 8e9)
        with pytest.raises(ValueError, match="TCP with SACK"):
            SackTCP(env, flow, TCPReno(), host=host)
        assert not host.senders
