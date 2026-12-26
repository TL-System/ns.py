"""One sender turn per ACK, including feedback returned inside out.put()."""

import simpy

from ns.flow.flow import AppType, Flow
from ns.packet.packet import Packet
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.port.wire import Wire
from tests.packet.test_bbr_generator import DummyCC


class CountingEnvironment(simpy.Environment):
    steps = 0

    def step(self) -> None:
        super().step()
        self.steps += 1


def test_bulk_ack_only_costs_the_network_delivery() -> None:
    env = CountingEnvironment()
    # A one-packet window empties on *every* ACK. The timer can stay armed
    # across the refill. The whole transfer ends before the first timeout.
    flow = Flow(1, "a", "b", size=128 * 512)
    sender = TCPPacketGenerator(env, flow, DummyCC(cwnd=512))
    sink = TCPSink(env)
    wire = Wire(env, lambda: 0.001)
    sender.out, wire.out, sink.out = wire, sink, sender
    env.run()
    assert sender.last_ack == sink.bytes_delivered == flow.size
    assert wire.packets_rec == 128
    # Start and completion, plus timer initialization, stop, exit and wakeup.
    assert env.steps <= 128 + 6


def test_last_send_completes_action_before_the_last_ack() -> None:
    env = simpy.Environment()
    flow = Flow(1, "a", "b", size=1200, start_time=2, finish_time=5)
    sender = TCPPacketGenerator(env, flow, DummyCC(cwnd=512))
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


def test_finish_can_be_awaited_while_blocked() -> None:
    env = simpy.Environment()
    flow = Flow(1, "a", "b", size=1024, finish_time=0.2)
    sender = TCPPacketGenerator(env, flow, DummyCC(cwnd=512))
    sink = TCPSink(env)
    wire = Wire(env, lambda: 0.3)
    sender.out, wire.out, sink.out = wire, sink, sender
    env.run(until=sender.action)
    assert env.now == 0.2
    env.run()
    assert sender.last_ack == sender.next_seq == 512


def test_ack_sends_due_writes_inline_without_redrawing() -> None:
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
    sender = TCPPacketGenerator(env, flow, DummyCC(cwnd=512))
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


def test_future_write_keeps_its_time_when_an_ack_intervenes() -> None:
    env = simpy.Environment()
    intervals = iter([0.1, 0.2])
    flow = Flow(1, "a", "b", size=1024, typ=AppType.VIDEO,
                arrival_dist=lambda: next(intervals))
    sender = TCPPacketGenerator(env, flow, DummyCC(cwnd=512))
    sink = TCPSink(env)
    wire = Wire(env, lambda: 0.01)
    sender.out, wire.out, sink.out = wire, sink, sender
    env.run()
    assert sink.packet_times[1] == [0.1, 0.3]
    assert sender.last_ack == 1024
