"""Go-back-N pacing and recovery as seen on the wire and by the application."""

from types import SimpleNamespace

import pytest
import simpy

from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.scheduler.pfc import PFC
from ns.utils.schedule import call_at, seconds, to_ns


class Wire:
    """Trace every attempt and optionally lose one packet."""

    def __init__(self, destination: Host, lose: int | None = None) -> None:
        self.destination = destination
        self.lose = lose
        self.frames: list[Packet] = []

    def put(self, packet: Packet) -> None:
        self.frames.append(packet)
        if len(self.frames) != self.lose:
            self.destination.put(packet)


def test_go_back_n_accepts_a_receiver_adapter() -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    a.out, b.out = b, a
    sink = RoCESink(env, host=b, size=100)
    adapter = SimpleNamespace(host=b, size=100, put=sink.put, duplicate_ack=True)
    b.receivers.update({0: adapter})
    sender = RoCEPacketGenerator(
        env,
        Flow(0, 0, 1, size=100),
        host=a,
        mtu=100,
        rto=1e-6,
        sink=b.receivers[0],
    )
    env.run()
    assert sender.snd_una == sink.bytes_delivered == 100


def test_window_may_be_crossed_and_completion_waits_for_the_final_ack() -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    a.out = wire = Wire(b)
    b.out = a
    flow = Flow(5, "a", "b", size=350, start_time=seconds(10))
    sink = RoCESink(env, host=b, size=350, ack_every_packets=2)
    sender = RoCEPacketGenerator(
        env,
        flow,
        host=a,
        mtu=100,
        rto=0,
        window=101,
        sink=sink,
    )
    env.run(until=seconds(425))
    assert sink.bytes_delivered == 350 and sender.snd_una == 200
    assert not sender.action.triggered
    env.run(until=sender.action)
    assert to_ns(env.now) == 488
    assert sender.snd_una == sender.bytes_emitted == 350
    assert [(p.packet_id, p.size, p.uid) for p in wire.frames] == [
        (0, 100, 1),
        (100, 100, 2),
        (200, 100, 3),
        (300, 50, 4),
    ]
    assert [to_ns(p.time) for p in wire.frames] == [10, 110, 274, 374]
    assert all(p.ect and p.kind == "roce_data" for p in wire.frames)
    assert all(p.sent_time == p.time for p in wire.frames)


def test_nack_at_zero_rewinds_without_a_timer() -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    a.out = wire = Wire(b, lose=1)
    b.out = a
    flow = Flow(1, "a", "b", size=250)
    b.receivers[1] = sink = RoCESink(env, host=b, size=250)
    sender = RoCEPacketGenerator(env, flow, host=a, mtu=100, rto=0)
    env.run(until=sender.action)
    assert [(p.packet_id, p.size) for p in wire.frames] == [
        (0, 100),
        (100, 100),
        (200, 50),
        (0, 100),
        (100, 100),
        (200, 50),
    ]
    # The short last packet started at 200 ns. Its full MTU turn is 300 ns.
    assert [to_ns(p.time) for p in wire.frames] == [0, 100, 200, 300, 400, 500]
    assert [p.uid for p in wire.frames] == list(range(1, 7))
    assert sender.bytes_emitted == sink.bytes_delivered == 250
    assert sender.retransmissions == 3
    assert sender.timeouts == 0


@pytest.mark.parametrize("rto_ns", [0, 163, 164, 165])
def test_ack_at_the_deadline_wins_over_the_timeout(rto_ns: int) -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    a.out = wire = Wire(b)
    b.out = a
    sink = RoCESink(env, host=b, size=100)
    sender = RoCEPacketGenerator(
        env,
        Flow(0, 0, 1, size=100),
        host=a,
        mtu=100,
        rto=seconds(rto_ns),
        sink=sink,
    )
    env.run(until=sender.action)
    assert to_ns(env.now) == 164
    env.run()  # A duplicate reply after completion must be harmless.
    assert len(wire.frames) == (2 if rto_ns == 163 else 1)
    assert sender.timeouts == sender.retransmissions == len(wire.frames) - 1
    assert sender.snd_una == sink.bytes_delivered == 100


@pytest.mark.parametrize("rto_ns", [0, 500])
def test_lost_final_ack_needs_a_timeout(rto_ns: int) -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    a.out = b
    b.out = Wire(a, lose=1)
    sink = RoCESink(env, host=b, size=100)
    sender = RoCEPacketGenerator(
        env,
        Flow(0, 0, 1, size=100),
        host=a,
        mtu=100,
        rto=seconds(rto_ns),
        sink=sink,
    )
    env.run()
    assert sender.action.triggered == (rto_ns > 0)
    assert sink.bytes_delivered == 100
    assert sender.snd_una == (100 if rto_ns else 0)
    assert sink.arrivals[0] == [seconds(t) for t in ([100, 600] if rto_ns else [100])]


def test_timeout_rearms_while_paused_and_an_older_ack_cancels_the_retry() -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    a.out = wire = Wire(b)
    b.out = a
    b.pause(0)
    sink = RoCESink(env, host=b, size=150)
    sender = RoCEPacketGenerator(
        env,
        Flow(0, 0, 1, size=150),
        host=a,
        mtu=100,
        rto=seconds(200),
        sink=sink,
    )
    call_at(env, 150, a.pause, 0)
    call_at(env, 420, b.resume, 0)
    call_at(env, 550, a.resume, 0)
    env.run()
    assert sender.action.triggered
    assert sender.timeouts == 2
    assert sender.retransmissions == 0
    assert sender.snd_una == sender.next_psn == 150
    assert [p.packet_id for p in wire.frames] == [0, 100]


def test_rate_changes_keep_a_pending_tick_and_a_waiting_turn() -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    a.out, b.out = b, a
    sink = RoCESink(env, host=b, size=350)
    sender = RoCEPacketGenerator(
        env,
        Flow(0, 0, 1, size=350),
        host=a,
        mtu=100,
        rto=0,
        rate=4e9,
        sink=sink,
    )

    def change(rate: int) -> None:
        sender.rate = rate

    call_at(env, 100, change, 8_000_000_000)  # Keep the tick at 200.
    call_at(env, 250, change, 4_000_000_000)  # Already waiting for 300.
    env.run(until=sender.action)
    assert [to_ns(t) for t in sink.packet_times[0]] == [0, 200, 300, 500]


def test_a_slower_rate_is_rechecked_when_the_tick_fires() -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    a.out, b.out = b, a
    sink = RoCESink(env, host=b, size=200)
    sender = RoCEPacketGenerator(
        env,
        Flow(1, 0, 1, size=200),
        host=a,
        mtu=100,
        rate=4e9,
        rto=0,
        sink=sink,
    )
    env.run(until=seconds(100))
    sender.rate = 2_000_000_000
    env.run(until=sender.action)
    assert sink.arrivals[1] == [seconds(100), seconds(500)]


def test_refuse_stalled_pairs_before_allocating_the_timer_token() -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    flow = Flow(0, "a", "b", size=150)
    silent = RoCESink(env, host=b, size=150, duplicate_ack=False)
    with pytest.raises(ValueError, match="duplicate_ack"):
        RoCEPacketGenerator(env, flow, host=a, mtu=100, rto=1e-6, sink=silent)
    slow = RoCESink(env, host=b, size=150, ack_every_packets=3)
    with pytest.raises(ValueError, match="window"):
        RoCEPacketGenerator(env, flow, host=a, mtu=100, rto=0, window=100, sink=slow)
    assert a.next_packet_id() == 0
    # Crossing the window by one packet suffices to elicit the final ACK.
    RoCEPacketGenerator(env, flow, host=a, mtu=100, rto=0, window=101, sink=slow)


@pytest.mark.parametrize("custom", [False, True])
def test_pfc_priority_and_classifier_must_be_set_together(custom: bool) -> None:
    env = simpy.Environment()
    pfc = PFC(100, 0, 500, priority=(lambda _: 0) if custom else None)
    host = Host(env, 8e9, pfc=pfc)
    flow = Flow(7, "a", "b", size=100)
    with pytest.raises(ValueError, match="priority="):
        RoCEPacketGenerator(
            env,
            flow,
            host=host,
            mtu=100,
            rto=0,
            priority=None if custom else 0,
        )
    assert env.peek() == float("inf")
    sender = RoCEPacketGenerator(
        env,
        flow,
        host=host,
        mtu=100,
        rto=0,
        priority=0 if custom else None,
    )
    assert sender.priority == (0 if custom else flow.fid)


def test_refuse_invalid_sender_settings() -> None:
    env = simpy.Environment()
    a = Host(env, 8e9)
    flow = Flow(0, "a", "b", size=100)
    with pytest.raises(ValueError, match="size"):
        RoCEPacketGenerator(env, Flow(0, 0, 1), host=a, mtu=100, rto=0)
    with pytest.raises(ValueError, match="finish_time"):
        timed = Flow(0, 0, 1, size=100, finish_time=1)
        RoCEPacketGenerator(env, timed, host=a, mtu=100, rto=0)
    with pytest.raises(ValueError, match="start_time"):
        early = Flow(0, 0, 1, size=100, start_time=-1)
        RoCEPacketGenerator(env, early, host=a, mtu=100, rto=0)
    with pytest.raises(ValueError, match="mtu"):
        RoCEPacketGenerator(env, flow, host=a, mtu=0, rto=0)
    with pytest.raises(ValueError, match="rate"):
        RoCEPacketGenerator(env, flow, host=a, mtu=100, rto=0, rate=0)
    with pytest.raises(ValueError, match="host"):
        RoCEPacketGenerator(env, flow, host=Host(env, 1e9 / 3), mtu=100, rto=0)
    with pytest.raises(ValueError, match="rto"):
        RoCEPacketGenerator(env, flow, host=a, mtu=100, rto=-1)
    with pytest.raises(ValueError, match="window"):
        RoCEPacketGenerator(env, flow, host=a, mtu=100, rto=0, window=-1)
