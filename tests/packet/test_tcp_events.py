"""One sender turn per ACK, including feedback returned inside out.put()."""

import numpy as np
import pytest
import simpy

from ns.flow.flow import AppType, Flow
from ns.host.host import Host
from ns.packet.bbr_generator import BBRPacketGenerator
from ns.packet.packet import Packet
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.port.wire import Wire
from tests.packet.test_bbr_generator import DummyCC

type Sender = TCPPacketGenerator | BBRPacketGenerator


@pytest.fixture(params=[TCPPacketGenerator, BBRPacketGenerator], ids=["tcp", "bbr"])
def sender_type(request: pytest.FixtureRequest) -> type[Sender]:
    return request.param


class CountingEnvironment(simpy.Environment):
    steps = 0

    def step(self) -> None:
        super().step()
        self.steps += 1


def test_bulk_ack_only_costs_the_network_delivery(sender_type: type[Sender]) -> None:
    env = CountingEnvironment()
    # A one-packet window empties on *every* ACK. The timer can stay armed
    # across the refill. The whole transfer ends before the first timeout.
    flow = Flow(1, "a", "b", size=128 * 512)
    sender = sender_type(env, flow, DummyCC(cwnd=512), debug=False)
    sink = TCPSink(env)
    wire = Wire(env, lambda: 0.001)
    sender.out, wire.out, sink.out = wire, sink, sender
    env.run()
    assert sender.last_ack == sink.bytes_delivered == flow.size
    assert wire.packets_rec == 128
    # Start and completion, plus timer initialization, stop, exit and wakeup.
    assert env.steps <= 128 + 6


def test_short_application_gaps_reuse_the_timer_wakeup(sender_type: type[Sender]) -> None:
    env = CountingEnvironment()
    flow = Flow(1, "a", "b", size=64 * 512, typ=AppType.VIDEO,
                arrival_dist=lambda: 0.01, size_dist=lambda: 512)
    sender = sender_type(env, flow, DummyCC(cwnd=512), debug=False)
    sink = TCPSink(env)
    wire = Wire(env, lambda: 0.001)
    sender.out, wire.out, sink.out = wire, sink, sender
    env.run()
    assert sender.last_ack == sink.bytes_delivered == flow.size
    assert wire.packets_rec == 64
    # One application write and one delivery per segment. No process churn
    # between the ACK at 11 ms and the next write at 20 ms (and so on).
    assert env.steps <= 2 * 64 + 6


@pytest.mark.parametrize("gap", [0.01, 2.0])
def test_next_flight_owns_its_full_timeout(sender_type: type[Sender], gap: float) -> None:
    env = simpy.Environment()
    flow = Flow(1, "a", "b", size=1024, typ=AppType.VIDEO,
                arrival_dist=lambda: gap, size_dist=lambda: 512)
    sender = sender_type(env, flow, DummyCC(cwnd=512), debug=False)
    sink = TCPSink(env)
    sink.out = sender
    times: list[float] = []

    class LoseSecond:
        def put(self, packet: Packet) -> None:
            times.append(env.now)
            if len(times) != 2:
                sink.put(packet)

    sender.out = LoseSecond()
    env.run()
    assert times == [gap, 2 * gap, 2 * gap + 1]
    assert sender.last_ack == sink.bytes_delivered == flow.size


def test_last_send_completes_action_before_the_last_ack(sender_type: type[Sender]) -> None:
    env = simpy.Environment()
    flow = Flow(1, "a", "b", size=1200, start_time=2, finish_time=5)
    sender = sender_type(env, flow, DummyCC(cwnd=512), debug=False)
    sink = TCPSink(env)
    wire = Wire(env, lambda: 0.1)
    sender.out, wire.out, sink.out = wire, sink, sender
    assert type(sender.action) is simpy.Event
    env.run(until=sender.action)
    assert env.now == 2.2
    assert (sender.next_seq, sender.last_ack) == (1200, 1024)
    env.run()
    assert sender.last_ack == 1200
    assert env.now < 5


def test_sender_and_sink_share_host_queues(sender_type: type[Sender]) -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    a.out, b.out = b, a
    flow = Flow(5, "a", "b", size=600)
    sender = sender_type(env, flow, DummyCC(cwnd=512), host=a, debug=False)
    b.receivers[5] = sink = TCPSink(env, host=b)
    env.run(until=sender.action)
    assert sender.timer is not None and sender.timer.origin is a.origin
    env.run()
    assert sender.last_ack == sink.bytes_delivered == 600
    assert a.next_packet_id() == b.next_packet_id() == 2


def test_finish_can_be_awaited_while_blocked(sender_type: type[Sender]) -> None:
    env = simpy.Environment()
    flow = Flow(1, "a", "b", size=1024, finish_time=0.2)
    sender = sender_type(env, flow, DummyCC(cwnd=512), debug=False)
    sink = TCPSink(env)
    wire = Wire(env, lambda: 0.3)
    sender.out, wire.out, sink.out = wire, sink, sender
    env.run(until=sender.action)
    assert env.now == 0.2
    env.run()
    assert sender.last_ack == sender.next_seq == 512


def test_ack_sends_due_writes_inline_without_redrawing(sender_type: type[Sender]) -> None:
    env = simpy.Environment()
    draws: list[str] = []
    sent: list[tuple[float, int]] = []

    def interval() -> float:
        draws.append("interval")
        return 0.1

    def size() -> float:
        draws.append("size")
        return 512.5

    class Capture:
        def put(self, packet: Packet) -> None:
            sent.append((env.now, packet.packet_id))

    flow = Flow(1, "a", "b", size=1536, typ=AppType.VIDEO,
                arrival_dist=interval, size_dist=size)
    sender = sender_type(env, flow, DummyCC(cwnd=512), debug=False)
    sender.out = Capture()
    env.run(until=0.4)
    ack = Packet(0, 40, 0, flow_id=10001)
    ack.ack = 512
    sender.put(ack)
    assert sent == [(0.1, 0), (0.4, 512)]
    ack.ack = 1024
    sender.put(ack)
    assert sent[-1] == (0.4, 1024)
    assert sender.action.triggered
    assert draws == ["interval", "size"] * 3


def test_future_write_keeps_its_time_when_an_ack_intervenes(sender_type: type[Sender]) -> None:
    env = simpy.Environment()
    intervals = iter([0.1, 0.2])
    flow = Flow(1, "a", "b", size=1024, typ=AppType.VIDEO,
                arrival_dist=lambda: next(intervals))
    sender = sender_type(env, flow, DummyCC(cwnd=512), debug=False)
    sink = TCPSink(env)
    wire = Wire(env, lambda: 0.01)
    sender.out, wire.out, sink.out = wire, sink, sender
    env.run()
    assert sink.packet_times[1] == [0.1, 0.3]
    assert sender.last_ack == 1024


def test_numpy_write_uses_python_integer_bytes(sender_type: type[Sender]) -> None:
    env = simpy.Environment()
    # Neither a float round-trip nor fixed-width multiplication preserves this.
    sizes = np.array([2**53 + 1], dtype=np.int64)
    flow = Flow(1, "a", "b", typ=AppType.VIDEO, arrival_dist=lambda: 0.1,
                size_dist=lambda: sizes[0])
    sender = sender_type(env, flow, DummyCC(cwnd=512), debug=False)
    sender.out = Wire(env, lambda: 1.0)
    env.run(until=0.15)
    assert sender.next_seq == 512
    assert type(sender.send_buffer) is int
    assert sender.send_buffer * 1_000_000_000 == (2**53 + 1) * 1_000_000_000


def test_pacing_shares_one_wakeup_across_ack_arrivals() -> None:
    env = CountingEnvironment()
    flow = Flow(1, "a", "b", size=1200)
    cc = DummyCC(cwnd=1000, mss=300)
    cc.pacing_rate = 3000
    sender = BBRPacketGenerator(env, flow, cc, debug=False)

    class SplittingReceiver:
        def put(self, packet: Packet) -> None:
            times.append(env.now)
            for offset in range(10, 301, 10):
                ack = Packet(0, 40, 0, flow_id=10001)
                ack.ack = packet.packet_id + offset
                wire.put(ack)

    times: list[float] = []
    wire = Wire(env, lambda: 0.05)
    sender.out, wire.out = SplittingReceiver(), sender
    env.run()
    assert times == [0, 0.1, 0.2, 0.3]
    assert sender.last_ack == 1200
    # A timer can stop between flights. No ACK adds another pacing wake.
    assert env.steps <= 120 + 4 + 4 * 4 + 1


def retry_with_feedback(sender: Sender, partial: int, final: int | None) -> None:
    """Send two notifications inside the first retry, before put returns."""
    output = sender.out

    def acknowledge(seq: int) -> None:
        ack = Packet(0, 40, 0, flow_id=sender.flow.fid + 10000)
        ack.ack = seq
        sender.put(ack)

    class Feedback:
        def put(self, packet: Packet) -> None:
            output.put(packet)
            if packet.packet_id == 0:
                acknowledge(partial)
                if final is None:
                    sender.timeout_callback(partial)
                else:
                    acknowledge(final)

    sender.out = Feedback()
    for _ in range(3):
        acknowledge(0)
