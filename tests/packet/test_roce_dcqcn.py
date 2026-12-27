"""When Go-back-N reads DCQCN, including replies that advance no bytes."""

import pytest
import simpy

from ns.flow.dcqcn import DCQCN
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.packet.sink import PacketSink
from ns.utils.recorder import Tap
from ns.utils.schedule import call_at, seconds, to_ns


def reply(ack: int, *, marked: bool = True, nack: bool = False) -> Packet:
    packet = Packet(0, 64, 0)
    packet.kind = "roce_nack" if nack else "roce_ack"
    packet.ack = ack
    packet.ece = marked
    return packet


@pytest.mark.parametrize(("ack", "nack"), [(0, False), (100, False), (0, True)])
def test_stale_echo_changes_rate_but_keeps_the_deadline(ack: int, nack: bool) -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    host.out = PacketSink(env)
    cc = DCQCN(8e9, g=0, rate_decrease_interval_ns=34)
    sender = RoCEPacketGenerator(
        env,
        Flow(0, 0, 1, size=500),
        host=host,
        mtu=100,
        rto=seconds(150),
        cc=cc,
    )
    frames: list[Packet] = []
    sender.on_frame = frames.append
    call_at(env, 110, sender.put, reply(100, marked=False))
    call_at(env, 165, sender.put, reply(ack, nack=nack))
    env.run(until=seconds(261))
    assert sender.snd_una == 100
    assert sender.timeouts == 1  # 110 + 150, even with feedback at 165.
    assert cc.rate == sender.rate == 4_000_000_000
    env.run(until=seconds(401))
    assert [(to_ns(p.time), p.packet_id) for p in frames] == [
        (0, 0),
        (100, 100),
        (200, 200),
        (400, 100),
    ]


def test_nack_at_the_frontier_requests_replay_and_feeds_the_controller() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    host.out = sink = PacketSink(env)
    sender = RoCEPacketGenerator(
        env,
        Flow(0, 0, 1, size=300),
        host=host,
        mtu=100,
        rto=0,
        cc=DCQCN(8e9, g=0, rate_decrease_interval_ns=89),
    )
    call_at(env, 110, sender.put, reply(0, nack=True))
    env.run()
    assert sender.retransmissions == 2
    assert [to_ns(t) for t in sink.packet_times[0]] == [0, 100, 200, 400, 600]
    assert not sender.action.triggered
    assert to_ns(env.now) == 700  # No controller timer keeps the run alive.


def test_echo_precedes_tied_alpha_cut_and_service() -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    sink = RoCESink(env, host=b, size=500, ack_size=100)

    def mark_first_two(packet: Packet) -> None:
        packet.ce = packet.packet_id < 200
        b.put(packet)

    a.out, b.out = Tap(mark_first_two), a
    cc = DCQCN(8e9, g=1, alpha_resume_interval_ns=100, rate_decrease_interval_ns=99)
    sender = RoCEPacketGenerator(
        env,
        Flow(0, 0, 1, size=500),
        host=a,
        mtu=100,
        rto=0,
        sink=sink,
        cc=cc,
    )
    env.run(until=sender.action)
    # The first echo at 200 arms both timers for 300. The second at 300
    # holds alpha at one, so the frame starting then earns a 200 ns gap.
    assert [to_ns(t) for t in sink.packet_times[0]] == [0, 100, 200, 300, 500]
    assert sender.rate == 4_000_000_000
    assert to_ns(env.now) == 700


@pytest.mark.parametrize(("interval", "gbps"), [(98, 4), (99, 8), (100, 8)])
def test_final_ack_freezes_before_tied_timers_and_late_echoes(
    interval: int,
    gbps: int,
) -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    host.out = PacketSink(env)
    cc = DCQCN(8e9, g=0, rate_decrease_interval_ns=interval, rp_timer_ns=50)
    sender = RoCEPacketGenerator(
        env,
        Flow(0, 0, 1, size=200),
        host=host,
        mtu=100,
        rto=0,
        cc=cc,
    )
    call_at(env, 164, sender.put, reply(100))
    call_at(env, 264, sender.put, reply(200))
    call_at(env, 900, sender.put, reply(100))
    env.run(until=sender.action)
    assert to_ns(env.now) == 264
    env.run()
    assert cc.rate == sender.rate == gbps * 10**9


def test_scaled_window_rounds_down_and_a_cut_delays_the_next_turn() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    host.out = sink = PacketSink(env)
    cc = DCQCN(8e9, rate=4e9, g=0, rate_decrease_interval_ns=99)
    sender = RoCEPacketGenerator(
        env,
        Flow(0, 0, 1, size=300),
        host=host,
        mtu=100,
        rto=0,
        cc=cc,
        window=201,
        variable_window=True,
    )
    # At half rate a 201-byte window holds just one 100-byte frame.
    call_at(env, 300, sender.put, reply(100))
    call_at(env, 550, sender.put, reply(200, marked=False))
    env.run()
    assert sender.rate == 2_000_000_000
    assert [to_ns(t) for t in sink.packet_times[0]] == [0, 300, 700]


def test_variable_window_checks_first_and_later_ack_groups_at_different_rates() -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)

    def pair(size: int, window: int) -> RoCEPacketGenerator:
        cc = DCQCN(8e9, rate=4e9, min_rate=4_000_000_000)
        sink = RoCESink(env, host=b, size=size, ack_every_packets=2)
        return RoCEPacketGenerator(
            env,
            Flow(size, 0, 1, size=size),
            host=a,
            mtu=100,
            rto=0,
            sink=sink,
            cc=cc,
            window=window,
            variable_window=True,
        )

    with pytest.raises(ValueError, match="window"):
        pair(300, 201)  # Initial 100 bytes cannot reach the first ACK.
    with pytest.raises(ValueError, match="window"):
        pair(400, 202)  # 101 initially, but 100 at the even rate floor.
    assert a.next_packet_id() == 0
    pair(300, 202)  # Only one packet left after the first ACK.
    pair(400, 203)


def test_variable_window_requires_a_controller_and_a_positive_window() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    flow = Flow(0, 0, 1, size=300)
    with pytest.raises(ValueError, match="variable_window"):
        RoCEPacketGenerator(
            env,
            flow,
            host=host,
            mtu=100,
            rto=0,
            window=100,
            variable_window=True,
        )
    with pytest.raises(ValueError, match="window"):
        RoCEPacketGenerator(
            env,
            flow,
            host=host,
            mtu=100,
            rto=0,
            cc=DCQCN(8e9),
            variable_window=True,
        )
    with pytest.raises(ValueError, match="rate"):
        RoCEPacketGenerator(
            env,
            flow,
            host=host,
            mtu=100,
            rto=0,
            cc=DCQCN(8e9),
            rate=8e9,
        )
    assert env.peek() == float("inf")
