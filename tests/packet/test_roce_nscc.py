"""NSCC on a selective RoCE pair: which event calls which step, and whole runs.

The numbered cases are section 11 of the worked cases, computed by hand from Ultra Ethernet 1.1.
"""

from itertools import pairwise
from typing import Any

import networkx as nx
import pytest
import simpy

from ns.collectives.direct import all_to_all
from ns.collectives.message import Message, send
from ns.collectives.runner import Collective
from ns.flow.flow import Flow
from ns.flow.nscc import NSCC
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.roce_generator import SelectiveRoCE
from ns.packet.roce_sink import SelectiveAck, SelectiveNack, SelectiveRoCESink
from ns.port.wire import Wire
from ns.scheduler.base import Scheduler
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.trim import Trim
from ns.topos.network import Network
from ns.utils.recorder import Tap
from ns.utils.schedule import seconds, to_ns

RATE = 1e11


# 11. A flow of three packets of 4,000, 4,000 and 1,000 bytes, which leave at 0, 320 and 640


class Three:
    """The packets are lost on the wire. Replies come from the test."""

    def __init__(self, rto: int = 20_000) -> None:
        self.env = simpy.Environment()
        self.host = Host(self.env, RATE)
        self.host.trim = Trim(10_000)
        self.host.out = Tap(lambda _: None)
        sink = SelectiveRoCESink(self.env, host=Host(self.env, RATE), size=9_000, mtu=4_000)
        self.cc = NSCC(12_000)
        self.sender = SelectiveRoCE(
            self.env,
            Flow(0, 0, 1, size=9_000),
            host=self.host,
            sink=sink,
            rto=seconds(rto),
            retry_limit=7,
            cc=self.cc,
        )
        self.run(1_000)
        assert self.cc.inflight == 9_000
        assert self.sender._records == {0: (0, 0), 4_000: (320, 0), 8_000: (640, 0)}

        # Hold every repair at the card.
        self.host.pause(0)

    def run(self, time: int) -> None:
        self.env.run(until=seconds(time))

    def late_ack(self) -> None:
        """The ACK of packet 1: nothing below it has arrived, 16 units in all, no mark."""
        reply = SelectiveAck(0, 64, 4_000)
        reply.ack, reply.sack, reply.received_units = 0, frozenset([4_000]), 16
        self.host.put(reply)

    def nack(self, psn: int) -> None:
        self.host.put(SelectiveNack(0, 64, psn))


def test_11_the_timeout() -> None:
    three = Three()
    three.run(20_001)
    assert list(three.sender._repairs) == [0, 4_000, 8_000]
    assert (three.cc.cwnd, three.cc.inflight, three.cc.bytes_ignored) == (216_000, 0, 9_000)


def test_11_a_timeout_after_a_nack() -> None:
    three = Three()
    three.nack(0)
    assert three.cc.inflight == 5_000
    three.run(21_001)
    assert three.sender.timeouts == 1
    assert three.cc.inflight == 0


def test_11_an_ack_after_the_timeout() -> None:
    three = Three()
    three.run(20_500)
    three.late_ack()
    assert list(three.sender._repairs) == [0, 8_000]
    assert (three.cc.inflight, three.cc.cwnd) == (-96, 216_620)
    assert three.sender._records.keys() == {0, 8_000}


def test_11_the_same_ack_without_the_timeout() -> None:
    three = Three(rto=100_000)
    three.run(20_500)
    three.late_ack()
    assert three.cc.inflight == 4_904


def test_11_a_nack() -> None:
    three = Three()
    three.run(20_001)
    before = dict(vars(three.cc))
    three.nack(0)
    assert vars(three.cc) == before


def test_11_packets_that_are_sent_again() -> None:
    three = Three()
    records = []
    for time in (5_000, 9_000, 12_000):
        three.run(time)
        three.nack(0)
        three.host.resume(0)
        three.run(time + 100)
        three.host.pause(0)
        records.append(three.sender._records[0])
    assert records == [(5_000, 1), (9_000, 2), (12_000, 2)]


def test_11_repairs_wait_for_the_window() -> None:
    three = Three()
    three.run(20_001)
    for inflight, blocked in ((0, False), (212_000, False), (212_001, True)):
        three.cc.inflight = inflight
        assert three.sender._blocked() is blocked


# The receiver


def test_a_second_copy_does_not_count() -> None:
    env = simpy.Environment()
    sink = SelectiveRoCESink(env, host=Host(env, RATE), size=20_000, mtu=4_000)
    replies: list[SelectiveAck] = []
    sink.out = Tap(replies.append)
    for psn, again in ((4_000, False), (4_000, True), (0, True), (0, False), (16_000, False)):
        packet = Packet(0, 4_000, psn)
        packet.retransmission = again
        sink.put(packet)
    # 4,000, 8,000 and 12,000 bytes are 15.625, 31.25 and 46.875 units.
    assert [reply.received_units for reply in replies] == [16, 16, 32, 32, 47]
    assert [reply.retransmission for reply in replies] == [False, True, True, False, False]


def test_the_ack_carries_its_wait_at_the_card() -> None:
    """The card of the receiver sends another frame first. The round trip leaves this wait out."""
    env = simpy.Environment()
    a, b = Host(env, RATE), Host(env, RATE)
    a.out, b.out = Wire(env, 1e-6, origin=a.origin), Wire(env, 1e-6, origin=b.origin)
    a.out.out, b.out.out = b, a
    sink = SelectiveRoCESink(env, host=b, size=4_000, mtu=4_000)
    cc = NSCC(12_000)
    SelectiveRoCE(env, Flow(0, 0, 1, size=4_000), host=a, sink=sink, rto=1e-3, cc=cc)
    replies: list[Packet] = []
    put = a.put
    b.out.out = Tap(lambda p: (replies.append(p), put(p) if p.flow_id == 0 else None))

    # The data arrives at 320 + 1,000 ns. The other frame of 5,000 bytes takes 1,000 to 1,400 ns.
    env.run(until=1e-6)
    b.tx.put(Packet(0, 5_000, 0, flow_id=9))
    env.run()
    (reply,) = [p for p in replies if p.flow_id == 0]
    assert (reply.kind, reply.turnaround_ns) == ("roce_nscc_ack", 80)
    # 320 + 1,000 for the data, and 6 + 1,000 for the ACK.
    assert cc.base_rtt_ns == 2_326


# Refused


@pytest.mark.parametrize("options", [{"window": 9_000}, {"rate": 1e10}])
def test_other_windows_and_rates_are_refused(options: dict[str, Any]) -> None:
    env = simpy.Environment()
    sink = SelectiveRoCESink(env, host=Host(env, RATE), size=9_000, mtu=4_000)
    with pytest.raises(ValueError, match="NSCC"):
        SelectiveRoCE(
            env,
            Flow(0, 0, 1, size=9_000),
            host=Host(env, RATE),
            sink=sink,
            rto=1e-3,
            cc=NSCC(12_000),
            **options,
        )


# Whole runs


def star(hosts: int, *, slow: tuple[int, ...] = (), **options: Any) -> Network:
    graph = nx.star_graph(["s", *range(hosts)])
    nx.set_node_attributes(graph, {v: "switch" if v == "s" else "host" for v in graph}, "type")
    for v in slow:
        graph["s"][v]["rate"] = RATE / 4
    return Network(simpy.Environment(), graph, RATE, delay=1e-6, **options)


def attach(net: Network, fid: int, src: int, dst: int, size: int, **options: Any) -> SelectiveRoCE:
    env = net.hosts[src].env
    net.route(fid, [src, "s", dst])
    sink = SelectiveRoCESink(env, host=net.hosts[dst], size=size, mtu=4_000)
    flow = Flow(fid, src, dst, size=size, start_time=options.pop("start_time", 0))
    # Two links each way, and three times the serialization of a frame or an ACK.
    options = {"rto": 1e-3, "retry_limit": 5000, "cc": NSCC(4_660)} | options
    return SelectiveRoCE(env, flow, host=net.hosts[src], sink=sink, **options)


def finish(net: Network, senders: list[SelectiveRoCE]) -> float:
    env = net.hosts[0].env
    env.run(until=env.all_of([s.action for s in senders]))
    assert all(s.action.value for s in senders)
    for sender in senders:
        # Nothing is on its way. The count of the receiver is less than a unit too high.
        assert sender._nscc is not None
        assert -256 < sender._nscc.inflight <= 0
        assert not sender._records
    return env.now


def port_to(net: Network, host: int) -> Scheduler:
    port = net.ports["s", host]
    assert isinstance(port, Scheduler)
    return port


def test_an_incast_with_trimming() -> None:
    """The headers tell the senders to slow down, so far fewer packets are trimmed than at a fixed
    rate, and the link stays busy."""

    def run(nscc: bool) -> tuple[int, float]:
        net = star(9, waiting_limit=20, trim=Trim(100_000))
        options: dict[str, Any] = {} if nscc else {"cc": None}
        senders = [attach(net, i, i, 8, 400_000, **options) for i in range(8)]
        if nscc:
            end = finish(net, senders)
        else:
            net.hosts[0].env.run()
            end = 0.0
        assert sum(s.timeouts for s in senders) == 0
        return port_to(net, 8).packets_trimmed, end

    trimmed, end = run(True)
    fixed, _ = run(False)
    assert 0 < trimmed < fixed / 4
    # 3.2 MB at 100 Gbit/s take 256 us.
    assert end < 1.15 * 256e-6


def test_marks_keep_the_queue_short() -> None:
    """Two long flows with marks at departure, from 20 % to 80 % of the bandwidth-delay product."""
    ramp = ECNRamp(11_650, 46_600, 1, 1_000_000, mark_at="departure")
    net = star(3, ecn=ramp)
    senders = [attach(net, i, i, 2, 4_000_000) for i in range(2)]
    env, port = net.hosts[0].env, net.ports["s", 2]
    assert isinstance(port, Scheduler)
    depths = []

    def watch():
        yield env.timeout(200e-6)
        while not senders[0].action.triggered:
            depths.append(port._waiting.byte_size)
            yield env.timeout(1e-6)

    env.process(watch())
    end = finish(net, senders)
    # 8 MB take 640 us, and the two flows share the link about equally.
    assert end < 1.05 * 640e-6
    assert max(depths) < 70_000
    ends = [s._last_frame_ns for s in senders]
    assert min(ends) > 0.8 * max(ends)


def test_losses_without_trimming() -> None:
    """A short queue drops packets, and the timeout repairs them."""
    net = star(5, waiting_limit=8)
    senders = [attach(net, i, i, 4, 200_000, rto=1e-4) for i in range(4)]
    finish(net, senders)
    assert sum(s.timeouts for s in senders) > 0


def test_a_repair_that_is_lost_too() -> None:
    """The second packet is lost twice. Its bytes leave `inflight` with each loss."""
    net = star(2)
    sender = attach(net, 0, 0, 1, 40_000, rto=1e-4)
    copies: list[int] = []
    wire = net.ports[0, "s"].out

    def put(packet: Packet) -> Any:
        if packet.packet_id == 4_000:
            copies.append(to_ns(net.hosts[0].env.now))
            if len(copies) < 3:
                return None
        return wire.put(packet)

    net.ports[0, "s"].out = Tap(put)
    finish(net, [sender])
    assert (len(copies), sender.timeouts, sender.retransmissions) == (3, 2, 2)


def test_it_paces_at_the_slower_link() -> None:
    """The receiver has a link of a quarter of the rate, so frames leave 1,280 ns apart."""
    net = star(2, slow=(1,))
    sender = attach(net, 0, 0, 1, 40_000, cc=NSCC(6_000))
    starts: list[int] = []
    sender.on_frame = lambda _: starts.append(to_ns(net.hosts[0].env.now))
    finish(net, [sender])
    assert [b - a for a, b in pairwise(starts)][:3] == [1_280] * 3
    assert sender._nscc is not None
    assert sender._nscc.bdp == 25_000_000_000 * 6_000 // 8_000_000_000


def test_a_message_that_waits_starts_its_clocks_at_the_release() -> None:
    """The second message of a collective waits for the first."""
    net = star(3, trim=Trim(100_000), waiting_limit=100)
    env = net.hosts[0].env
    clocks: list[tuple[int, int]] = []

    def tcp(*_: Any) -> Any:
        raise AssertionError

    def roce(flow: Flow, src: Host, dst: Host) -> Any:
        assert flow.size is not None
        cc = NSCC(4_660)
        sink = SelectiveRoCESink(env, host=dst, size=int(flow.size), mtu=4_000)
        sender = SelectiveRoCE(env, flow, host=src, sink=sink, rto=1e-3, cc=cc)
        sender.on_frame = lambda _: clocks.append((cc.last_adjust_ns, cc.last_dec_ns))
        return sender, sink

    messages: list[Message] = []
    after = send(messages, 0, 1, range(40_000))
    send(messages, 1, 2, range(40_000), after)
    job = Collective(net, messages, [0, 1, 2], tcp, roce=roce)
    env.run()
    assert job.done.triggered
    release = to_ns(job.started[1])
    assert release > 5_000
    assert clocks[10] == (release, release)


def test_a_collective_over_nscc() -> None:
    net = star(4, trim=Trim(100_000), waiting_limit=6)
    env = net.hosts[0].env
    senders: list[SelectiveRoCE] = []

    def tcp(*_: Any) -> Any:
        raise AssertionError

    def roce(flow: Flow, src: Host, dst: Host) -> Any:
        assert flow.size is not None
        sink = SelectiveRoCESink(env, host=dst, size=int(flow.size), mtu=4_000)
        cc = NSCC(4_660)
        senders.append(
            SelectiveRoCE(env, flow, host=src, sink=sink, rto=1e-3, retry_limit=1000, cc=cc)
        )
        return senders[-1], sink

    job = Collective(net, all_to_all(4, 400_000), [0, 1, 2, 3], tcp, roce=roce)
    env.run()
    assert job.done.triggered
    assert len(senders) == 12
    assert sum(s.timeouts for s in senders) == 0
