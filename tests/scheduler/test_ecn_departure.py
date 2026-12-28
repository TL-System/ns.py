"""The ECN mark at departure: worked cases, computed by hand from Ultra Ethernet 1.1.

The ramp has room for 10,000 bytes, starts at 2,000 and is certain from 6,000 on, with pmax = 1/2.
So with d bytes behind the leaving packet, the probability is (d - 2,000) / 8,000. `TOP` is the
largest draw: it marks only where the mark is certain.
"""

import pytest
import simpy

from ns.packet.packet import Packet
from ns.scheduler import ecn
from ns.scheduler.credit import Credit
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer
from ns.scheduler.pfc import PFC
from ns.scheduler.wrr import WRRServer
from ns.utils.recorder import Tap
from ns.utils.schedule import Origin, call_at

TOP = 2**64 - 1


def data(number: int, size: int, *, ce: bool = False, flow: int = 0) -> Packet:
    packet = Packet(0, size, number, flow_id=flow)
    packet.ce = ce
    return packet


def ack(number: int, size: int) -> Packet:
    packet = data(number, size)
    packet.ack = 0
    return packet


class Queue:
    """One FIFO output with the ramp, whose draws all give the same number."""

    def __init__(self, draw: int, monkeypatch: pytest.MonkeyPatch, mark_at: str = "departure"):
        monkeypatch.setattr(ecn, "mix", lambda *_: draw)
        self.env = simpy.Environment()
        ramp = ECNRamp(2000, 6000, "0.5", 10000, mark_at=mark_at)
        self.server = FIFOServer(self.env, 8e9, ecn=ramp)
        self.sent: list[tuple[int, bool]] = []
        self.server.out = Tap(lambda packet: self.sent.append((packet.packet_id, packet.ce)))

    def put(self, *packets: Packet) -> list[bool]:
        """Return which packets were kept."""
        return [self.server.put(packet) is not None for packet in packets]


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch):
    """Send packets that all wait at once, and return their numbers and marks on the wire."""

    def run(packets: list[Packet], draw: int, mark_at: str = "departure"):
        queue = Queue(draw, monkeypatch, mark_at)
        assert all(queue.put(*packets))
        queue.env.run()
        return queue.sent

    return run


def test_1_an_arrival_is_never_marked(monkeypatch: pytest.MonkeyPatch) -> None:
    marks = {}
    for mark_at in ("arrival", "departure"):
        packets = [data(1, 6000), data(2, 1000)]
        Queue(TOP, monkeypatch, mark_at).put(*packets)
        marks[mark_at] = packets[1].ce
    assert marks == {"arrival": True, "departure": False}


def test_2_the_capacity_holds_at_arrival(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Queue(0, monkeypatch).put(data(1, 9000), data(2, 1000)) == [True, True]
    queue = Queue(0, monkeypatch)
    assert queue.put(data(1, 9000), data(2, 1001)) == [True, False]
    assert queue.server.packets_dropped == 1


def test_3_a_packet_that_leaves_nothing_behind(wire) -> None:
    assert wire([data(1, 6000)], TOP, "arrival") == [(1, True)]
    assert wire([data(1, 6000)], 0) == [(1, False)]


@pytest.mark.parametrize(
    ("behind", "draw", "marked"),
    [
        # 4. On the ramp: 4,000 bytes behind, so 1/4. The packet itself would make it 3/8.
        (4000, 2**62, False),
        (4000, 2**62 - 1, True),
        # 5. The two ends.
        (2000, 0, False),
        (6000, TOP, True),
        (5999, TOP, False),
    ],
)
def test_4_and_5_the_ramp(wire, behind: int, draw: int, marked: bool) -> None:
    assert wire([data(1, 1000), data(2, behind)], draw)[0] == (1, marked)


@pytest.mark.parametrize("third", [False, True])
def test_6_the_same_nanosecond(monkeypatch: pytest.MonkeyPatch, third: bool) -> None:
    """Packet 3 arrives when packet 1 leaves, and counts, although its event was created later."""
    queue = Queue(TOP, monkeypatch)
    queue.put(data(0, 1000), data(1, 1000), data(2, 5000))
    # Packet 0 takes 1,000 ns.
    if third:
        call_at(queue.env, 1000, queue.server.put, data(3, 1000))
    queue.env.run()
    assert queue.sent[1] == (1, third)


def test_7_three_packets_together(wire) -> None:
    def three() -> list[Packet]:
        return [data(i, 3000) for i in (1, 2, 3)]

    assert wire(three(), TOP, "arrival") == [(1, False), (2, True), (3, True)]
    assert wire(three(), TOP) == [(1, True), (2, False), (3, False)]


def test_8_an_ack_counts_and_is_not_marked(wire) -> None:
    assert wire([ack(1, 64), data(2, 6000)], 0)[0] == (1, False)
    assert wire([data(1, 1000), data(2, 5936), ack(3, 64)], TOP)[0] == (1, True)


def test_9_the_bytes_of_a_paused_class_count(monkeypatch: pytest.MonkeyPatch) -> None:
    queue = Queue(TOP, monkeypatch)
    queue.server.pause(1)
    queue.put(data(1, 6000, flow=1), data(2, 1000, flow=2))
    queue.env.run()
    assert queue.sent == [(2, True)]


def test_10_a_mark_of_an_earlier_switch_stays(wire) -> None:
    assert wire([data(1, 1000, ce=True)], TOP) == [(1, True)]


def test_11_without_the_option(wire) -> None:
    assert wire([data(1, 1000), data(2, 6000)], 0, "arrival")[0] == (1, False)


def test_12_the_checks() -> None:
    env = simpy.Environment()
    ramp = ECNRamp(2000, 6000, "0.5", 10000, mark_at="departure")
    credit = Credit(100, 1000)
    with pytest.raises(ValueError, match="arrival"):
        FIFOServer(env, 8e9, ecn=ramp, credit=credit)
    FIFOServer(env, 8e9, ecn=ramp, pfc=PFC(5000, 2500, 20000))
    FIFOServer(env, 8e9, ecn=ECNRamp(2000, 6000, "0.5", 10000), credit=credit)
    # Without a ramp there is no option to set. An unknown name is refused.
    with pytest.raises(ValueError, match="mark_at"):
        ECNRamp(2000, 6000, "0.5", 10000, mark_at="service")


def test_the_classes_share_one_depth(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not a numbered case: with WRR, the bytes of both classes count for a leaving packet."""
    monkeypatch.setattr(ecn, "mix", lambda *_: TOP)
    env = simpy.Environment()
    ramp = ECNRamp(2000, 6000, "0.5", 10000, mark_at="departure")
    server = WRRServer(env, 8e9, [1, 1], ecn=ramp)
    sent = []
    server.out = Tap(lambda packet: sent.append((packet.packet_id, packet.ce)))
    for packet in (data(1, 1000), data(2, 3000), data(3, 3000, flow=1)):
        server.put(packet)
    env.run()
    assert sent == [(1, True), (3, False), (2, False)]


def test_a_numbered_port_draws_as_at_arrival() -> None:
    """The draw belongs to the port and the packet, wherever the mark is decided.

    Each packet meets 50,000 bytes: with itself at arrival, and behind itself at departure.
    """

    def marked(uid: int, mark_at: str) -> bool:
        env = simpy.Environment()
        ramp = ECNRamp(1000, 100_000, 1, 100_000, seed=3, mark_at=mark_at)
        server = FIFOServer(env, 8e9, ecn=ramp, origin=Origin(9))
        server.out = Tap(lambda _: None)
        packet, other = data(1, 1000), data(2, 49_000 if mark_at == "arrival" else 50_000)
        packet.uid, other.uid = uid, 10**6
        for item in (other, packet) if mark_at == "arrival" else (packet, other):
            server.put(item)
        env.run()
        return packet.ce

    arrival = [marked(uid, "arrival") for uid in range(64)]
    assert arrival == [marked(uid, "departure") for uid in range(64)]
    assert 16 < sum(arrival) < 48
