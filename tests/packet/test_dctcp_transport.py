"""Exercise ECN and loss feedback through real TCP senders and receivers."""

import pytest
import simpy

from ns.flow.cc import TCPReno
from ns.flow.cubic import TCPCubic
from ns.flow.dctcp import DCTCP
from ns.flow.flow import Flow
from ns.packet.packet import Packet
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.port.wire import Wire


class Capture:
    def __init__(self) -> None:
        self.packets: list[Packet] = []

    def put(self, packet: Packet) -> None:
        self.packets.append(packet)


def test_echo_is_per_arrival_even_on_duplicates_and_gap_closure() -> None:
    env = simpy.Environment()
    sink = TCPSink(env)
    sink.out = acks = Capture()
    for seq, mark in [(100, True), (100, False), (0, True), (0, False)]:
        data = Packet(0, 100, seq, flow_id=7)
        assert not (data.ect or data.ce or data.ece)
        data.ect = True
        data.ce = mark
        sink.put(data)
    assert [(p.ack, p.ece) for p in acks.packets] == [
        (0, True),
        (0, False),
        (200, True),
        (200, False),
    ]
    assert all(p.flow_id == 10007 and not p.ect and not p.ce for p in acks.packets)
    assert sink.bytes_delivered == 200


def test_a_mark_is_echoed_only_to_an_ecn_capable_sender() -> None:
    """Days marks Reno and CUBIC data too, but only DCTCP hears about it."""
    env = simpy.Environment()
    sink = TCPSink(env)
    sink.out = acks = Capture()
    for seq, capable in [(0, False), (100, True)]:
        data = Packet(0, 100, seq, flow_id=7)
        data.ect, data.ce = capable, True
        sink.put(data)
    assert [p.ece for p in acks.packets] == [False, True]


def test_dctcp_counts_marked_bytes_before_refilling_the_window() -> None:
    env = simpy.Environment()
    cc = DCTCP(mss=1000)
    sender = TCPPacketGenerator(env, Flow(1, "a", "b", size=4000), cc)
    receiver = TCPSink(env)
    receiver.out = sender

    class ThresholdQueue(Capture):
        def put(self, packet: Packet) -> None:
            super().put(packet)
            waiting = sum(p.size for p in self.packets)
            packet.ce = packet.ect and waiting > 1000

    sender.out = queue = ThresholdQueue()
    env.run(until=0.1)
    assert [p.ect for p in queue.packets] == [True, True]
    # ACK 1 closes the initial window before the next two packets are sent.
    receiver.put(queue.packets.pop(0))
    assert (cc.window_end, cc.alpha, cc.cwnd) == (2000, 15 / 16, 3000)
    assert [p.packet_id for p in queue.packets] == [1000, 2000, 3000]
    receiver.put(queue.packets.pop(0))
    assert (cc.bytes_acked, cc.bytes_marked, cc.cwnd) == (1000, 1000, 3000)
    receiver.put(queue.packets.pop(0))
    # The closing ACK was marked too. Alpha = (15/16)^2 + 1/16.
    assert (cc.window_end, cc.alpha) == (4000, 241 / 256)
    assert cc.cwnd == cc.ssthresh == 3000 * (512 - 241) // 512
    receiver.put(queue.packets.pop(0))
    assert (sender.last_ack, cc.bytes_marked) == (4000, 1000)


@pytest.mark.parametrize("controller", [TCPReno, TCPCubic])
def test_plain_tcp_ignores_echoed_marks(controller: type[TCPReno | TCPCubic]) -> None:
    env = simpy.Environment()
    cc = controller(mss=1000, cwnd=1000)
    sender = TCPPacketGenerator(env, Flow(2, "a", "b", size=1000), cc)
    sender.out = link = Capture()
    env.run(until=0.1)
    (data,) = link.packets
    assert not data.ect
    receiver = TCPSink(env)
    receiver.out = sender
    data.ce = True
    receiver.put(data)
    assert cc.cwnd == 2000


@pytest.mark.parametrize("window,losses", [(5, 2), (3, 3)])
def test_dctcp_retries_holes_and_keeps_ect_on_every_attempt(
    window: int,
    losses: int,
) -> None:
    env = simpy.Environment()
    cc = DCTCP(mss=100, cwnd=window * 100)
    flow = Flow(4, "a", "b", size=window * 100)
    sender = TCPPacketGenerator(env, flow, cc)
    receiver = TCPSink(env)
    wire = Wire(env, lambda: 0.01)
    wire.out, receiver.out = receiver, sender

    class LosePrefix(Capture):
        def put(self, packet: Packet) -> None:
            super().put(packet)
            if len(self.packets) > losses:
                wire.put(packet)

    sender.out = link = LosePrefix()
    env.run(until=0.015 if window == 5 else 1.005)
    assert sender.recovery_high_sequence == cc.recovery_high_sequence == flow.size
    assert sender.in_fast_recovery == cc.in_fast_recovery == (window == 5)
    assert sender.dupack == cc.duplicate_acks == window - losses
    assert cc.cwnd == (550 if window == 5 else 100)
    env.run(until=1.1)
    assert all(packet.ect and not packet.ce for packet in link.packets)
    retries = [p.packet_id for p in link.packets[window:]]
    assert retries == list(range(0, losses * 100, 100))
    assert sender.last_ack == receiver.bytes_delivered == flow.size
    assert not sender.in_fast_recovery and not cc.in_fast_recovery
