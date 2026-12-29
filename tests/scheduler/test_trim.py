"""Packet trimming: worked cases, computed by hand from Ultra Ethernet 1.1.

Unless a case says otherwise, a trimmed packet has 64 bytes, the high queue holds 200 bytes with a
trimmed packet and 264 with a control packet, and the data queue holds 2 waiting packets.
"""

from typing import Any, cast

import networkx as nx
import pytest
import simpy

from ns.collectives.direct import all_to_all
from ns.collectives.runner import Collective
from ns.flow.dcqcn import DCQCN
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.roce_generator import RoCEPacketGenerator, SelectiveRoCE
from ns.packet.roce_sink import RoCESink, SelectiveAck, SelectiveNack, SelectiveRoCESink
from ns.port.wire import Wire
from ns.scheduler import ecn
from ns.scheduler.credit import Credit
from ns.scheduler.drr import DRRServer
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer
from ns.scheduler.pfc import PFC
from ns.scheduler.trim import HIGH, Trim
from ns.scheduler.wfq import WFQServer
from ns.topos.network import Network
from ns.topos.routing import SprayFeedback
from ns.utils.recorder import Tap
from ns.utils.schedule import SERVICE, call_at, seconds, to_ns

RATE = 1e11
CFG = Trim(200, control_capacity=264)

# A packet as the cases write it: number, bytes, mark.
type Row = tuple[int, int, bool]


def data(number: int, size: int = 4096, *, ce: bool = False, trimmable: bool = True) -> Packet:
    packet = Packet(0, size, number)
    packet.kind = "roce_data"
    packet.trimmable, packet.ce = trimmable, ce
    return packet


def header(number: int, size: int = 64, *, code: int = 1) -> Packet:
    packet = data(number, size)
    packet.trimmed = code
    return packet


def ack(number: int, size: int = 64) -> Packet:
    packet = Packet(0, size, number)
    packet.kind, packet.ack = "roce_ack", 0
    return packet


class PortWith:
    """A FIFO output that sends packet 0, with these packets waiting."""

    def __init__(
        self,
        low: list[Packet],
        high: list[Packet],
        *,
        ramp: ECNRamp | None = None,
        last_hop: bool = False,
        busy: bool = True,
    ) -> None:
        self.env = simpy.Environment()
        self.server = FIFOServer(self.env, RATE, waiting_limit=2, ecn=ramp)
        self.server.set_trim(CFG, last_hop=last_hop)
        self.sent: list[Row] = []
        self.server.out = Tap(self._note)
        if busy:
            self.server.put(data(0))
            self.env.run(until=1e-9)
        for packet in (*low, *high):
            assert self.server.put(packet) is not None
        for packet, given in zip(low, [False] * len(low), strict=True):
            packet.ce = given

    def _note(self, packet: Packet) -> None:
        self.sent.append((packet.packet_id, int(packet.size), packet.ce))

    def arrive(self, packet: Packet) -> str:
        before = self.server.packets_trimmed, self.server.packets_dropped, packet.ce
        kept = self.server.put(packet) is not None
        trimmed = self.server.packets_trimmed - before[0]
        assert self.server.packets_dropped - before[1] == (not kept)
        if not kept:
            assert not trimmed
            return "dropped"
        if trimmed:
            return "trimmed"
        return "marked" if packet.ce != before[2] else "queued"

    @property
    def low(self) -> list[Row]:
        return [(p.packet_id, int(p.size), p.ce) for _, p in self.server._queue]

    @property
    def high(self) -> list[tuple[int, int, bool, int]]:
        queue = self.server._high
        assert queue is not None
        return [(p.packet_id, int(p.size), p.ce, p.trimmed) for p in queue.packets]


def two() -> list[Packet]:
    return [data(1), data(2)]


TWO = [(1, 4096, False), (2, 4096, False)]


# The switch


def test_1_room_for_one_more() -> None:
    port = PortWith([data(1)], [])
    assert port.arrive(data(2)) == "queued"
    assert (port.low, port.high) == (TWO, [])


def test_2_a_full_queue_trims_the_arriving_packet() -> None:
    port = PortWith(two(), [])
    assert port.arrive(data(3, ce=True)) == "trimmed"
    assert (port.low, port.high) == (TWO, [(3, 64, True, 1)])


def test_3_at_a_port_to_a_host() -> None:
    port = PortWith(two(), [], last_hop=True)
    assert port.arrive(data(3)) == "trimmed"
    assert port.high == [(3, 64, False, 2)]


def test_4_the_high_queue_is_full() -> None:
    port = PortWith(two(), [header(5), header(6), header(7)])
    assert port.arrive(data(3)) == "dropped"
    assert [row[0] for row in port.high] == [5, 6, 7]
    assert (port.server.packets_dropped, port.server.packets_trimmed) == (1, 0)


@pytest.mark.parametrize(("size", "outcome"), [(8, "queued"), (9, "dropped")])
def test_5_the_boundary_of_the_high_queue(size: int, outcome: str) -> None:
    port = PortWith([], [header(5), header(6), header(7, size)])
    assert port.arrive(header(8)) == outcome


def test_6_a_control_packet_has_its_own_limit() -> None:
    port = PortWith(two(), [header(5), header(6), header(7)])
    assert port.arrive(ack(8)) == "queued"
    assert [row[0] for row in port.high] == [5, 6, 7, 8]
    assert port.low == TWO


def test_7_a_trimmed_packet_at_the_next_switch() -> None:
    port = PortWith(two(), [], last_hop=True)
    assert port.arrive(header(9)) == "queued"
    assert port.high == [(9, 64, False, 1)]
    assert port.server.packets_trimmed == 0


def test_8_other_data_is_dropped() -> None:
    port = PortWith(two(), [])
    assert port.arrive(data(3, 1000, trimmable=False)) == "dropped"
    assert (port.low, port.high) == (TWO, [])


def test_9_a_packet_smaller_than_a_trimmed_one() -> None:
    port = PortWith(two(), [])
    assert port.arrive(data(3, 40)) == "trimmed"
    assert port.high == [(3, 40, False, 1)]


def step() -> ECNRamp:
    """A mark from 5,000 bytes on, and room for 8,192 bytes of data."""
    return ECNRamp(5000, 5000, 1, 8192)


def test_10_with_a_ramp() -> None:
    port = PortWith([data(1)], [header(5), header(6), header(7)], ramp=step())
    assert port.arrive(data(2)) == "marked"
    assert port.low == [(1, 4096, False), (2, 4096, True)]

    port = PortWith([data(1, 4097)], [], ramp=step())
    assert port.arrive(data(2)) == "trimmed"
    assert port.high == [(2, 64, False, 1)]


def test_11_service() -> None:
    port = PortWith(two(), [header(3)])
    assert port.server.current_packet is not None
    assert port.server.current_packet.packet_id == 0
    port.env.run()
    # Packet 0 is not interrupted. Then the trimmed packet goes first.
    assert [row[0] for row in port.sent] == [0, 3, 1, 2]


@pytest.mark.parametrize(
    ("packet", "end", "arrival"), [(data(1), 1328, 1828), (header(1), 1006, 1506)]
)
def test_12_times(packet: Packet, end: int, arrival: int) -> None:
    env = simpy.Environment(seconds(1000))
    server = FIFOServer(env, RATE, waiting_limit=2)
    server.set_trim(CFG)
    times = []
    wire = Wire(env, seconds(500))
    server.out = Tap(lambda p: (times.append(to_ns(env.now)), wire.put(p)))
    wire.out = Tap(lambda _: times.append(to_ns(env.now)))
    server.put(packet)
    env.run()
    assert times == [end, arrival]


# The receiver: 40,000 bytes in packets of 4,000, and a window of 4 packets


def receive(packet: Packet, delivered: int = 8000, buffered: tuple[int, ...] = (12000,)):
    """Give a packet to a receiver in this state. Return its replies."""
    env = simpy.Environment()
    sink = SelectiveRoCESink(env, host=Host(env, RATE), size=40000, mtu=4000, reorder_packets=4)
    sink.bytes_delivered, sink._buffered = delivered, set(buffered)
    replies: list[Packet] = []
    sink.out = Tap(replies.append)
    sink.put(packet)

    # A trimmed packet changes nothing and is not counted as delivered.
    assert (sink.bytes_delivered, sink._buffered) == (delivered, set(buffered))
    assert not sink.packets_received
    return replies


def arrival(psn: int, *, code: int = 1, ce: bool = False, retransmission: bool = False) -> Packet:
    packet = header(psn, code=code)
    packet.ce, packet.retransmission, packet.spray_value = ce, retransmission, 5
    packet.sent_time = 3e-6
    return packet


def nack(psn: int, *, reason: int = 1, ce: bool = False, value: int | None = 5) -> SelectiveNack:
    reply = SelectiveNack(0, 64, psn)
    reply.reason, reply.ece, reply.spray_value = reason, ce, value
    return reply


def fields(reply: Packet) -> tuple[int, int, int, bool, bool, int | None]:
    assert isinstance(reply, SelectiveNack)
    size = int(reply.size)
    return (
        reply.packet_id,
        size,
        reply.reason,
        reply.ece,
        reply.retransmission,
        reply.spray_value,
    )


def test_13_a_trimmed_packet_gets_a_nack() -> None:
    (reply,) = receive(arrival(8000))
    assert fields(reply) == (8000, 64, 0x01, False, False, 5)
    assert reply.is_roce_control
    assert reply.sent_time == 3e-6


def test_14_the_nack_repeats_what_the_packet_carries() -> None:
    (reply,) = receive(arrival(8000, code=2, ce=True, retransmission=True))
    assert fields(reply) == (8000, 64, 0x02, True, True, 5)


@pytest.mark.parametrize("psn", [12000, 0])
def test_15_a_trimmed_copy_of_a_packet_that_is_there(psn: int) -> None:
    (reply,) = receive(arrival(psn))
    assert reply.packet_id == psn


def test_16_the_window() -> None:
    assert [reply.packet_id for reply in receive(arrival(20000))] == [20000]
    assert receive(arrival(24000)) == []
    assert [reply.packet_id for reply in receive(arrival(8000), 24000, ())] == [8000]
    assert receive(arrival(4000), 24000, ()) == []


@pytest.mark.parametrize("psn", [40000, 4001, -4000])
def test_13_no_packet_begins_there(psn: int) -> None:
    with pytest.raises(ValueError, match="aligned"):
        receive(arrival(psn))


# The sender: the same transfer at 100 Gb/s, a timeout of 50,000 ns and 2 retries


class Pair:
    """Packets 0 to 5 are sent, and 0, 1 and 3 are acknowledged, so the window is full.

    The timer was last set at 10,000 ns. The clock stands at 20,000 ns.
    """

    def __init__(self) -> None:
        self.env = env = simpy.Environment()
        self.host = Host(env, RATE)
        self.sent: list[tuple[int, int, int, bool]] = []
        self.host.out = Tap(self._note)
        sink = SelectiveRoCESink(env, host=Host(env, RATE), size=40000, mtu=4000, reorder_packets=4)
        flow = Flow(0, 0, 1, size=40000)
        self.sender = SelectiveRoCE(
            env, flow, host=self.host, sink=sink, rto=seconds(50000), retry_limit=2
        )
        self.host.spray_feedback[0] = SprayFeedback(lambda value: value, 8, 0, 0, 1000, 100)
        env.run(until=seconds(10000))
        self.ack(4000, 0)
        self.ack(8000, 4000)
        self.ack(8000, 12000, 12000)
        env.run(until=seconds(20000))
        assert [row[1] for row in self.sent] == [0, 4000, 8000, 12000, 16000, 20000]
        self.sent.clear()

    def _note(self, packet: Packet) -> None:
        # The packet has just left the card.
        start = to_ns(self.env.now) - 320
        self.sent.append((start, packet.packet_id, int(packet.size), packet.retransmission))

    def ack(self, cumulative: int, trigger: int, *sack: int) -> None:
        reply = SelectiveAck(0, 64, trigger)
        reply.ack, reply.sack = cumulative, frozenset(sack)
        self.host.put(reply)

    def state(self) -> tuple[int, int, set[int], list[int], int]:
        s = self.sender
        return s.snd_una, s.bytes_emitted, set(s._acked), list(s._repairs), s.retry_count

    def next_timeout(self) -> int:
        """Run without any reply until the timer expires."""
        while not self.sender.timeouts:
            self.env.step()
        return to_ns(self.env.now)


def test_17_and_18_a_nack_queues_one_repair() -> None:
    pair = Pair()
    assert pair.state() == (8000, 24000, {12000}, [], 0)
    pair.host.put(nack(16000))
    assert pair.state() == (8000, 24000, {12000}, [16000], 0)
    # It leaves at once, alone, although the window is full. The timer starts again.
    assert pair.next_timeout() == 70000
    assert pair.sent == [(20000, 16000, 4000, True)]


def test_17_without_a_nack() -> None:
    assert Pair().next_timeout() == 60000


@pytest.mark.parametrize("psn", [12000, 4000])
def test_19_a_nack_for_an_acknowledged_packet(psn: int) -> None:
    pair = Pair()
    before = pair.state()
    pair.host.put(nack(psn, ce=True))
    assert pair.state() == before
    assert not pair.host.spray_feedback[0].held
    assert pair.next_timeout() == 60000
    assert pair.sent == []


def test_20_an_ack_takes_the_repair_back() -> None:
    pair = Pair()
    pair.host.put(nack(16000))
    # In the same nanosecond, before the card chooses.
    pair.ack(8000, 16000, 12000, 16000)
    assert pair.state() == (8000, 24000, {12000, 16000}, [], 0)
    pair.env.run(until=seconds(60000))
    assert pair.sent == []


@pytest.mark.parametrize(
    ("now", "timeouts", "deadline"), [(20_000, 0, 70_000), (40_000, 2, 240_000)]
)
def test_21_nacks_do_not_count_as_retries(now: int, timeouts: int, deadline: int) -> None:
    pair = Pair()
    if timeouts:
        pair.env.run(until=seconds(now))
        pair.sender.retry_count = timeouts
    pair.host.put(nack(8000))
    assert pair.state()[3:] == ([8000], timeouts)
    assert not pair.sender.exhausted
    timer = pair.sender.timer
    assert timer is not None and to_ns(timer.timer_expiry) == deadline

    # A second NACK while the packet still waits does nothing.
    pair.host.pause(0)
    pair.env.run(until=seconds(now + 1000))
    pair.host.put(nack(8000))
    assert pair.state()[3:] == ([8000], timeouts)
    assert to_ns(timer.timer_expiry) == deadline
    pair.host.resume(0)
    pair.env.run(until=seconds(now + 2000))
    assert pair.sent == [(now + 1000, 8000, 4000, True)]


# The choice of paths


@pytest.mark.parametrize(
    ("reason", "ce", "value", "held"),
    [
        (1, False, 5, {5: 21000}),
        (1, True, 5, {5: 21000}),
        (2, True, 5, {5: 21000}),
        (2, False, 5, {}),
        (1, False, None, {}),
    ],
)
def test_22_and_23_the_hold(reason: int, ce: bool, value: int | None, held: dict) -> None:
    pair = Pair()
    pair.host.put(nack(16000, reason=reason, ce=ce, value=value))
    assert pair.host.spray_feedback[0].held == held


# The checks


def fifo(waiting_limit: int = 2, **options) -> FIFOServer:
    return FIFOServer(simpy.Environment(), RATE, waiting_limit=waiting_limit, **options)


def test_24_the_checks_of_the_switch() -> None:
    fifo().set_trim(CFG)
    with pytest.raises(ValueError, match="flow control"):
        fifo(pfc=PFC(5000, 2500, 20000)).set_trim(CFG)
    with pytest.raises(ValueError, match="flow control"):
        fifo(credit=Credit(100, 1000)).set_trim(CFG)
    with pytest.raises(ValueError, match="WFQ"):
        WFQServer(simpy.Environment(), RATE, [1], waiting_limit=2).set_trim(CFG)
    with pytest.raises(ValueError, match="limit"):
        fifo(0).set_trim(CFG)
    with pytest.raises(ValueError, match="buffer"):
        server = fifo()
        server.set_buffer(4, "s")
        server.set_trim(CFG)
    for bad in ((200, 63, None), (63, 64, None), (200, 64, 199), (200, 64, 2**64), (1.5, 64, 2)):
        capacity, size, control = cast(tuple[Any, ...], bad)
        with pytest.raises(ValueError, match="Trimming"):
            Trim(capacity, size=size, control_capacity=control)
    assert Trim(200).control_capacity == 200


def test_24_packets_that_never_fit() -> None:
    port = PortWith([], [], ramp=step())
    with pytest.raises(ValueError, match="empty queue"):
        port.server.put(data(1, 8193, trimmable=False))
    with pytest.raises(ValueError, match="control"):
        port.server.put(ack(1, 265))


def one_switch(hosts: int = 3, **options: Any) -> Network:
    graph = nx.star_graph(["s", *range(hosts)])
    nx.set_node_attributes(graph, {v: "switch" if v == "s" else "host" for v in graph}, "type")
    return Network(simpy.Environment(), graph, RATE, **options)


def attach(net: Network, fid: int, src: int, dst: int, size: int, **options: Any) -> SelectiveRoCE:
    """Route and connect one selective RoCE pair."""
    env = net.hosts[src].env
    net.route(fid, [src, "s", dst])
    sizes = {"mtu": options.pop("mtu", 4096), "ack_size": options.pop("ack_size", 64)}
    sink = SelectiveRoCESink(env, host=net.hosts[dst], size=size, **sizes)
    options = {"rto": 1e-3, "retry_limit": 5000, **options}
    return SelectiveRoCE(
        env, Flow(fid, src, dst, size=size), host=net.hosts[src], sink=sink, **options
    )


def test_24_the_checks_of_a_pair() -> None:
    def net() -> Network:
        return one_switch(waiting_limit=2, trim=CFG)

    attach(net(), 0, 0, 1, 5000, mtu=65)
    with pytest.raises(ValueError, match="smaller"):
        attach(net(), 0, 0, 1, 5000, mtu=64)
    with pytest.raises(ValueError, match="DCQCN"):
        attach(net(), 0, 0, 1, 5000, cc=DCQCN(RATE))
    with pytest.raises(ValueError, match="control"):
        attach(net(), 0, 0, 1, 5000, ack_size=265)
    refused: list[dict[str, Any]] = [
        {"server": "WFQ", "weights": {0: 1}},
        {"pfc": PFC(5000, 2500, 20000)},
    ]
    for options in refused:
        with pytest.raises(ValueError, match="rimming"):
            one_switch(waiting_limit=2, trim=CFG, **options)
    with pytest.raises(ValueError, match="limit"):
        one_switch(trim=CFG)


# With the mark at departure


def test_25_the_mark_at_departure() -> None:
    def ramp() -> ECNRamp:
        return ECNRamp(5000, 5000, 1, 10000, mark_at="departure")

    def first(low: list[Packet], high: list[Packet]) -> tuple[int, bool]:
        port = PortWith(low, high, ramp=ramp(), busy=False)
        port.env.run()
        number, _, ce = port.sent[0]
        return number, ce

    assert first(two(), []) == (1, False)
    assert first([*two(), data(3, 904)], []) == (1, True)
    assert first([*two(), data(3, 904)], [header(5)]) == (5, False)

    # Bytes of the high queue never count: 4,900 stays below 5,000, though 4,900 + 192 does not.
    port = PortWith([data(1), data(2, 4900)], [header(5), header(6), header(7)], ramp=ramp())
    port.env.run()
    assert [(row[0], row[2]) for row in port.sent] == [(n, False) for n in (0, 5, 6, 7, 1, 2)]


@pytest.mark.parametrize("mark_at", ["arrival", "departure"])
def test_26_from_the_arrival_to_the_wire(monkeypatch: pytest.MonkeyPatch, mark_at: str) -> None:
    monkeypatch.setattr(ecn, "mix", lambda *_: 2**64 - 1)
    ramp = ECNRamp(20000, 80000, 1, 110000, mark_at=mark_at)
    port = PortWith([data(1, 4000), *(data(2, 4000) for _ in range(19))], [], ramp=ramp, busy=False)
    assert port.arrive(data(3)) == ("marked" if mark_at == "arrival" else "queued")
    port.env.run()
    marks = [(number, ce) for number, _, ce in port.sent]
    at_arrival = mark_at == "arrival"
    assert marks == [(1, not at_arrival), *[(2, False)] * 19, (3, at_arrival)]


# Whole runs


def test_an_incast_ends_without_a_timeout() -> None:
    """Every packet that finds no room costs a round trip, not a timeout."""

    def run(**options) -> tuple[list[SelectiveRoCE], Network, float]:
        net = one_switch(5, waiting_limit=4, delay=5e-7, **options)
        senders = [attach(net, i, i, 4, 100_000) for i in range(4)]
        env = net.hosts[0].env
        env.run(until=env.all_of([s.action for s in senders]))
        assert all(s.action.value for s in senders)
        return senders, net, env.now

    senders, net, end = run(trim=Trim(100_000))
    port = net.ports["s", 4]
    assert isinstance(port, FIFOServer)
    assert port.packets_trimmed > 10
    assert port.packets_dropped == 0
    assert sum(s.timeouts for s in senders) == 0
    # Every trimmed packet was sent again once, and nothing else.
    assert sum(s.retransmissions for s in senders) == port.packets_trimmed

    slow, _, slow_end = run()
    assert sum(s.timeouts for s in slow) > 0
    assert end < slow_end / 5


def test_a_trimmed_packet_can_be_lost() -> None:
    """The high queue has room for one header. The timeout repairs the rest."""
    net = one_switch(5, waiting_limit=1, delay=5e-7, trim=Trim(64))
    senders = [attach(net, i, i, 4, 40_000, rto=5e-5) for i in range(4)]
    net.hosts[0].env.run()
    assert all(s.action.value for s in senders)
    assert sum(s.timeouts for s in senders) > 0
    port = net.ports["s", 4]
    assert isinstance(port, FIFOServer)
    assert port.packets_trimmed > 0
    assert port.packets_dropped > 0


def test_go_back_n_beside_it_is_dropped() -> None:
    """Data of a Go-back-N pair is never trimmed, but its replies use the high queue."""
    net = one_switch(3, waiting_limit=2, trim=Trim(10_000))
    env = net.hosts[0].env
    selective = attach(net, 1, 1, 2, 200_000)
    net.route(0, [0, "s", 2])
    sink = RoCESink(env, host=net.hosts[2], size=200_000)
    old = RoCEPacketGenerator(
        env, Flow(0, 0, 2, size=200_000), host=net.hosts[0], mtu=4096, rto=1e-4, sink=sink
    )
    cut: list[Packet] = []
    port = net.ports["s", 2]
    assert isinstance(port, FIFOServer)
    wire = port.out
    port.out = Tap(lambda p: (cut.append(p) if p.trimmed else None, wire.put(p)))
    env.run()
    assert selective.action.value
    assert old.action.triggered
    assert port.packets_dropped > 0
    assert {p.flow_id for p in cut} == {1}
    assert {p.trimmed for p in cut} == {2}


def test_replies_of_all_flows_go_first() -> None:
    port = PortWith([data(1)], [])
    tcp_ack = Packet(0, 40, 9)
    tcp_ack.ack = 100
    port.server.put(tcp_ack)
    assert port.server.size(HIGH) == 1
    assert port.server.byte_size(HIGH) == 40
    assert port.server.total_packets() == 2
    port.env.run()
    assert [row[0] for row in port.sent] == [0, 9, 1]


def test_a_discipline_chooses_only_without_the_high_queue() -> None:
    """The deficits of DRR do not change while headers leave."""

    def order(headers: int) -> list[int]:
        env = simpy.Environment()
        server = DRRServer(env, RATE, [1, 2], waiting_limit=100)
        server.set_trim(Trim(10_000))
        sent: list[int] = []
        server.out = Tap(lambda p: sent.append(p.packet_id))
        for i in range(12):
            packet = data(i, 1500)
            packet.flow_id = i % 2
            server.put(packet)
        for i in range(headers):
            env.run(until=env.now + 3e-7)
            server.put(header(100 + i))
        env.run()
        return [number for number in sent if number < 100]

    assert order(5) == order(0)


@pytest.mark.parametrize(("time", "outcome"), [(328, "dropped"), (329, "queued")])
def test_a_header_that_arrives_when_another_leaves(time: int, outcome: str) -> None:
    """In that nanosecond the leaving header still counts, as in every queue of ns.py."""
    port = PortWith([], [header(5), header(6), header(7)])
    outcomes = []
    # Packet 0 ends after 328 ns, and header 5 starts. The arrival runs after that choice.
    call_at(port.env, time, lambda p: outcomes.append(port.arrive(p)), header(8), SERVICE, 1 << 90)
    port.env.run()
    assert outcomes == [outcome]


def test_a_collective_over_trimmed_links() -> None:
    net = one_switch(4, waiting_limit=1, delay=5e-7, trim=Trim(50_000))
    env = net.hosts[0].env

    def tcp(*_):
        raise AssertionError("no TCP flow here")

    def roce(flow: Flow, src: Host, dst: Host) -> Any:
        assert flow.size is not None
        sink = SelectiveRoCESink(env, host=dst, size=int(flow.size), mtu=4096)
        return SelectiveRoCE(env, flow, host=src, sink=sink, rto=1e-3, retry_limit=1000), sink

    job = Collective(net, all_to_all(4, 60_000), [0, 1, 2, 3], tcp, roce=roce)
    env.run()
    assert job.done.triggered
