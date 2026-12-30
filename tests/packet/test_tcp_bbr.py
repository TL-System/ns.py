"""Whole runs of TCP with BBR version 3, checked against what draft-ietf-ccwg-bbr-07 says."""

from itertools import pairwise
from random import Random
from typing import Any

import networkx as nx
import pytest
import simpy

from ns.collectives import all_to_all
from ns.collectives.runner import Collective
from ns.flow.bbr import BBR, BBRSender
from ns.flow.cubic import TCPCubic
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sack import SackSink, SackTCP
from ns.scheduler.ecn import ECNRamp
from ns.topos.fattree import build as build_fattree
from ns.topos.network import Network
from ns.topos.routing import all_shortest_paths
from ns.utils.schedule import Origin, call_at, seconds, to_ns

SECOND = 1_000_000_000
MS = 1_000_000


class Star:
    """Hosts 0, 1, ... send to one host behind a slow link, through one switch.

    The hosts have 1 Gbit/s, and a round trip is `rtt` seconds plus the time to send. `ccs` has the
    congestion control of each flow, and `lose` names packets to lose on the way: (first byte, how
    many times before).
    """

    def __init__(self, ccs, size, *, rate=8e6, rtt=10e-3, room=0, lose=(), starts=(), ecn=None):
        self.env = env = simpy.Environment()
        self.target = target = len(ccs)
        graph = nx.star_graph(["switch", *range(target + 1)])
        nx.set_node_attributes(graph, "host", "type")
        graph.nodes["switch"]["type"] = "switch"
        graph.edges["switch", target]["rate"] = rate
        self.net = net = Network(env, graph, rate=1e9, delay=rtt / 4, waiting_limit=room, ecn=ecn)
        self.port: Any = net.ports["switch", target]

        # What leaves each sender: (time, first byte).
        self.sent: list[list[tuple[int, int]]] = [[] for _ in ccs]
        self.lose = set(lose)
        self.senders, self.sinks = [], []
        for i, cc in enumerate(ccs):
            net.route(i, [i, "switch", target])
            start = starts[i] if starts else 0.0
            flow = Flow(i, i, target, size=size, start_time=start)
            self.senders.append(SackTCP(env, flow, cc, host=net.hosts[i]))
            self.sinks.append(SackSink(env, host=net.hosts[target]))
            net.hosts[target].receivers[i] = self.sinks[-1]
            net.hosts[i].out = Tap(self._forward(i, net.hosts[i].out))

    def _forward(self, i, wire):
        times: dict[int, int] = {}

        def put(packet):
            seq = packet.packet_id
            self.sent[i].append((to_ns(self.env.now), seq))
            times[seq] = times.get(seq, -1) + 1
            if (seq, times[seq]) not in self.lose:
                wire.put(packet)

        return put

    @property
    def rules(self) -> BBRSender:
        """The rules of the first flow."""
        rules = self.senders[0].rules
        assert isinstance(rules, BBRSender)
        return rules

    def watch(self):
        """Check every step of the senders, and note each change of state: (time, flow, state)."""
        states = []
        for i, sender in enumerate(self.senders):
            if isinstance(sender.rules, BBRSender):
                sender._act = self._checked(i, sender, sender._act, states)
        return states

    def _checked(self, i, sender, act, states):
        rules = sender.rules

        def checked(segments):
            now = to_ns(self.env.now)
            assert len(segments) <= 1
            assert rules.inflight == sum(p.size for p in rules.packets.values() if not p.is_lost)
            assert rules.departure_ns is None or rules.departure_ns > now
            starts = list(rules.packets)
            assert starts == sorted(starts)
            assert all(p.stop > rules.una for p in rules.packets.values())
            if [state for _, j, state in states if j == i][-1:] != [rules.state]:
                states.append((now, i, rules.state))
            act(segments)

        return checked

    def run(self):
        self.env.run()
        for sender, sink in zip(self.senders, self.sinks, strict=True):
            assert sink.bytes_delivered == sender.last_ack == sender.flow.size
        return self


class Tap:
    def __init__(self, put):
        self.put = put


def bbr(key=0, initial_rtt=None):
    return BBR(mss=1000, key=key, initial_rtt=initial_rtt)


def test_a_flow_goes_through_all_states():
    """A link of 1,000 packets per second, and a round trip of 11 ms: a BDP of 11 packets."""
    path = Star([bbr()], 12_000_000)
    states = path.watch()
    path.run()
    names = [state for _, _, state in states]
    assert names[:7] == ["startup", "drain", "cruise", "refill", "up", "down", "cruise"]

    # Every probe is refill, up, down. Each cruise is followed by the next probe or by ProbeRTT.
    after = {name: set() for name in names}
    for a, b in pairwise(names):
        after[a].add(b)
    assert after["refill"] == {"up"}
    assert after["up"] <= {"down", "probe_rtt"}
    assert after["down"] == {"cruise"}
    assert after["cruise"] <= {"refill", "probe_rtt"}
    assert after["probe_rtt"] == {"cruise"}

    # ProbeRTT comes 10 s after the first round trip was measured, and lasts 200 ms and a bit.
    ((begin, end),) = [
        (now, later) for (now, _, state), (later, _, _) in pairwise(states) if state == "probe_rtt"
    ]
    assert 10 * SECOND < begin < 10 * SECOND + 50 * MS
    assert 200 * MS < end - begin < 260 * MS

    # The bandwidth is that of the link, less nothing. No round trip was shorter than the first.
    assert path.rules.max_bw == 1_000_000
    # A packet takes 8 us and 1 ms to send on the two links, and its ACK 40 us and 0.32 us.
    assert path.rules.min_rtt_ns == 10 * MS + MS + 48_320
    assert path.port.packets_dropped == 0


def test_the_first_packets_are_paced():
    """2.77 times 10,000 bytes in 1 ms: a packet every 36.1 us. Then the window is full."""
    path = Star([bbr()], 100_000).run()
    times = [now for now, _ in path.sent[0][:10]]
    gaps = [b - a for a, b in pairwise(times)]
    assert set(gaps) == {36_101, 36_102}
    # The host needs 8 us to send a packet.
    assert times[0] == 8_000
    assert path.sent[0][10][0] > 10 * MS

    path = Star([bbr(initial_rtt=0.0277)], 100_000).run()
    times = [now for now, _ in path.sent[0][:10]]
    assert times == [8_000 + k * MS for k in range(10)]


def test_pacing_keeps_the_queue_short():
    """In cruise the rate is 1% below the link, so that a queue drains."""
    path = Star([bbr()], 3_000_000)
    queue = []
    act = path.senders[0]._act

    def note(segments):
        if path.rules.state == "cruise":
            queue.append(path.port.packet_count)
        act(segments)

    path.senders[0]._act = note
    path.run()
    # Only the start of a cruise has some packets to drain.
    assert sorted(queue)[len(queue) // 2] <= 1


def test_a_loss_that_ends_a_probe():
    """The window falls below what is in flight, so the segment to repair waits for more ACKs.

    16 Mbit/s and 10 ms are a BDP of 20 packets, and the queue has room for 14 more. An ACK comes
    every 0.5 ms, and each says that one more packet has left the network.
    """
    path = Star([bbr()], 4_000_000, rate=16e6, room=14)
    waits = []
    rules, act = path.rules, path.senders[0]._act
    state = rules.state

    def note(segments):
        nonlocal state
        if state == "up" and rules.state == "down" and rules.in_loss_recovery:
            waits.append((to_ns(path.env.now), rules.nxt, rules.cwnd, rules.inflight))
            assert not segments
        state = rules.state
        act(segments)

    path.senders[0]._act = note
    path.run()

    # Once the limit has settled, every other probe loses a packet with 37 in flight.
    settled = [(now, top) for now, top, *volumes in waits if volumes == [35_714, 37_000]]
    assert len(settled) > 1
    for now, top in settled:
        again, seq = next((t, seq) for t, seq in path.sent[0] if t > now)
        assert seq < top
        # Three packets have to leave the network. The host needs 8 us to send this one.
        assert again == now + 3 * MS // 2 + 8_000


def test_a_lost_packet_is_sent_again_after_three_later_ones():
    path = Star([bbr()], 60_000, lose=[(2_000, 0)])
    path.watch()
    path.run()
    times = [now for now, seq in path.sent[0] if seq == 2_000]
    assert len(times) == 2
    assert times[1] - times[0] < 30 * MS
    assert len(path.sent[0]) == 61


def test_a_retransmission_that_is_lost_waits_for_the_timer():
    """RFC 6675 cannot see it. After the timeout the window comes back at the end of the recovery."""
    path = Star([bbr()], 200_000, lose=[(2_000, 0), (2_000, 1)])
    path.watch()
    path.run()
    times = [now for now, seq in path.sent[0] if seq == 2_000]
    assert len(times) == 3
    assert times[2] - times[1] == SECOND
    assert path.rules.lost == 2_000
    assert path.rules.cwnd > 10_000


@pytest.mark.parametrize("room", [5, 12, 40])
def test_several_flows_share_a_link(room):
    """Whatever the queue holds, all data arrives, and the link is busy for most of the time."""
    path = Star([bbr(key=i) for i in range(4)], 1_000_000, rate=16e6, room=room)
    path.watch()
    path.run()
    assert path.port.packets_dropped > 0
    # 4,000 packets of 0.5 ms are 2 s. A timeout of a flow costs a second or two.
    ends = [sender.rules.delivered_ns for sender in path.senders]
    assert max(ends) < 5 * SECOND


def test_beside_cubic():
    """Both make progress: neither gets less than a fifth of what the link carried."""
    ccs = [bbr(), TCPCubic(mss=1000, cwnd=10_000)]
    path = Star(ccs, 40_000_000, rate=16e6, room=30)
    path.watch()
    path.env.run(until=15)
    shares = [sink.bytes_delivered for sink in path.sinks]
    assert sum(shares) > 0.9 * 30_000_000
    assert min(shares) > sum(shares) / 5


def test_a_later_start_moves_everything():
    runs = [Star([bbr()], 300_000, rate=16e6, room=14, starts=[t]).run() for t in (0.0, 2.5)]
    early, late = [path.sent[0] for path in runs]
    assert late == [(now + 2_500 * MS, seq) for now, seq in early]


def test_marks_change_nothing():
    """The draft leaves the response to ECN open, so packets of BBR do not ask for marks."""
    step = ECNRamp(1_000, 1_000, 1, 1_000_000)
    plain = Star([bbr()], 500_000, rate=16e6).run()
    marked = Star([bbr()], 500_000, rate=16e6, ecn=step).run()
    assert plain.sent == marked.sent


def test_an_ack_at_the_time_of_a_departure():
    """The ACK comes first and sends the packet. The departure then finds nothing to do."""
    env = simpy.Environment()
    host = Host(env, 8e12, origin=Origin(0), process_count=2)
    sent = []
    host.out = Tap(lambda p: sent.append((to_ns(env.now), p.packet_id)))
    sender = SackTCP(env, Flow(0, "a", "b", size=5_000), bbr(initial_rtt=0.0277), host=host)

    ack = Packet(0, 40, 0, flow_id=0)
    ack.ack, ack.sent_time = 1_000, 0
    call_at(env, 2 * MS, sender.put, ack)
    env.run(until=seconds(3 * MS))
    # 1,000 bytes in 2 ms make the pacing rate 2.77 * 500,000 less 1%: 729.3 us for a packet.
    assert sent == [(1, 0), (MS + 1, 1_000), (2 * MS + 1, 2_000), (2 * MS + 729_316, 3_000)]


def test_no_delay_at_all():
    """The ACK of a packet arrives while the packet is handed over."""
    env = simpy.Environment()
    sender = TCPPacketGenerator.__new__(SackTCP)
    sink = SackSink(env)
    SackTCP.__init__(sender, env, Flow(0, "a", "b", size=50_000), bbr())
    sender.out, sink.out = sink, sender
    env.run()
    assert sink.bytes_delivered == sender.last_ack == 50_000


@pytest.mark.parametrize("seed", range(20))
def test_random_losses(seed):
    """Whatever is lost, all bytes arrive, and the sender keeps the rules at every step."""
    rng = Random(seed)
    size = rng.randint(1, 300_000)
    lose = [(seq, i) for seq in range(0, size, 1000) for i in range(3) if rng.random() < 0.05]
    ccs = [bbr(key=seed, initial_rtt=rng.choice([None, 0.01]))]
    path = Star(ccs, size, rate=16e6, room=rng.choice([0, 6, 30]), lose=lose)
    path.watch()
    path.run()


def test_a_collective_can_use_it():
    env = simpy.Environment()
    graph = nx.star_graph(["switch", "a", "b", "c", "d"])
    nx.set_node_attributes(graph, "host", "type")
    graph.nodes["switch"]["type"] = "switch"
    net = Network(env, graph, rate=8e9, delay=1e-6, waiting_limit=8)
    sinks = []

    def tcp(flow, src, dst):
        sinks.append(SackSink(env, host=dst))
        return SackTCP(env, flow, bbr(flow.fid, 5e-6), host=src), sinks[-1]

    run = Collective(net, all_to_all(4, 400_000), ["a", "b", "c", "d"], tcp=tcp)
    env.run()
    assert run.done.processed
    assert sum(sink.bytes_delivered for sink in sinks) == 4 * 300_000


def test_paths_that_reorder_are_refused():
    """Both orders: first the route or first the sender."""
    graph = build_fattree(4)
    source, target = [n for n, kind in graph.nodes(data="type") if kind == "host"][::15]
    paths = all_shortest_paths(graph, source, target)
    flow = Flow(0, source, target, size=1000)
    for prepare in (Network.spray, Network.route_adaptive):
        net = Network(simpy.Environment(), graph, rate=1e9, adaptive=True)
        prepare(net, 0, paths)
        with pytest.raises(ValueError, match="BBR takes reordered packets for lost"):
            SackTCP(net.hosts[source].env, flow, bbr(), host=net.hosts[source])
        assert not net.hosts[source].senders

        net = Network(simpy.Environment(), graph, rate=1e9, adaptive=True)
        SackTCP(net.hosts[source].env, flow, bbr(), host=net.hosts[source])
        with pytest.raises(ValueError, match="BBR take"):
            prepare(net, 0, paths)
        assert not net.switches[paths[0][1]].demux.fib


def test_the_packets_of_a_flow_do_not_use_more_ids_for_pacing():
    """One ID after that of the first packet is for all departures. The others are consecutive."""
    path = Star([bbr()], 20_000)
    ids = []
    put = path.net.hosts[0].out.put
    path.net.hosts[0].out = Tap(lambda p: (ids.append(p.uid), put(p)))
    path.run()
    steps = [b - a for a, b in pairwise(ids)]
    assert steps[0] == 2 * steps[1]
    assert len(set(steps[1:])) == 1
