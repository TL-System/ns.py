"""What a shared card puts on the link, including simultaneous requests."""

import pytest
import simpy

from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.scheduler.credit import Credit
from ns.utils.schedule import TIMER, call_at, seconds, to_ns


class Link:
    def __init__(self, env: simpy.Environment) -> None:
        self.env = env
        self.rows: list[tuple[int, int, int]] = []

    def put(self, packet: Packet) -> None:
        assert isinstance(packet.flow_id, int)
        self.rows.append((to_ns(self.env.now), packet.flow_id, packet.packet_id))


def test_card_does_not_poll_finished_or_future_senders() -> None:
    reads = 0

    class CountedSender(RoCEPacketGenerator):
        def __getattribute__(self, name: str) -> object:
            nonlocal reads
            reads += 1
            return super().__getattribute__(name)

    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    a.out, b.out = b, a
    for fid in range(64):
        flow = Flow(fid, 0, 1, size=100, start_time=0 if fid < 32 else 1)
        CountedSender(
            env,
            flow,
            host=a,
            mtu=100,
            rto=0,
            sink=RoCESink(env, host=b, size=100),
        )
    env.run(until=seconds(4000))  # All 32 early senders have their final ACK.
    reads = 0
    active = RoCEPacketGenerator(
        env,
        Flow(64, 0, 1, size=1000),
        host=a,
        mtu=100,
        rto=0,
        sink=RoCESink(env, host=b, size=1000),
    )
    env.run(until=active.action)
    assert active.snd_una == 1000
    assert reads == 0


def test_feedback_goes_first_in_time_flow_and_transmission_order() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    host.out = link = Link(env)
    host.tx.put(Packet(0, 100, 0, flow_id=0))
    tcp = Packet(0, 40, 1, flow_id=0)
    tcp.ack = 100
    host.tx.put(tcp)

    # The first packet is already in service. TCP ACKs share the data queue.
    for when, fid, psn, kind in [
        (20, 3, 1, "roce_ack"),
        (20, 2, 2, "roce_nack"),
        (20, 2, 0, "roce_ack"),
        (100, 1, 3, "roce_ack"),
    ]:
        reply = Packet(0, 10, psn, flow_id=fid)
        reply.kind = kind
        reply.ack = psn
        call_at(env, when, host.tx.put, reply, TIMER)
    env.run()
    assert link.rows == [
        (100, 0, 0),
        (110, 2, 2),
        (120, 2, 0),
        (130, 3, 1),
        (140, 1, 3),
        (180, 0, 1),
    ]


def test_paused_feedback_keeps_its_place_on_resume() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    host.out = link = Link(env)
    host.pause(3)
    for fid in (1, 2, 3):
        packet = Packet(0, 10, 0, flow_id=fid)
        if fid == 3:
            packet.kind = "roce_nack"
            packet.ack = 0
        host.tx.put(packet)
    call_at(env, 10, host.resume, 3)
    env.run()
    assert link.rows == [(10, 1, 0), (20, 3, 0), (30, 2, 0)]


def test_selective_replies_precede_data_on_the_same_card() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    host.out = link = Link(env)
    host.tx.put(Packet(0, 100, 0, flow_id=0))
    for fid, kind in enumerate(("roce_selective_ack", "roce_nscc_ack", "roce_nack"), 1):
        reply = Packet(0, 32, 0, flow_id=fid)
        reply.kind = kind
        reply.ack = 0
        host.tx.put(reply)
    env.run()
    assert link.rows == [(32, 1, 0), (64, 2, 0), (96, 3, 0), (196, 0, 0)]


def test_queue_takes_one_turn_and_control_does_not_reset_the_round() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    host.out = link = Link(env)
    # Order comes from registration, even when flow IDs run backwards.
    for fid in (7, 2):
        flow = Flow(fid, "a", "b", size=200)
        RoCEPacketGenerator(env, flow, host=host, mtu=100, rto=0)
    for i in range(2):
        host.tx.put(Packet(0, 10, i, flow_id=0))
    reply = Packet(0, 10, 0, flow_id=3)
    reply.kind = "roce_ack"
    reply.ack = 100
    call_at(env, 30, host.tx.put, reply)
    env.run()
    assert link.rows == [
        (100, 7, 0),
        (110, 3, 0),
        (210, 2, 0),
        (220, 0, 0),
        (320, 7, 100),
        (420, 2, 100),
        (430, 0, 1),
    ]


def test_tied_start_beats_wrap_and_paused_senders_keep_their_places() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    host.out = link = Link(env)
    for fid, start, priority in [(0, 0, 2), (1, 100, 1), (2, 0, 2)]:
        flow = Flow(fid, "a", "b", size=200, start_time=seconds(start))
        RoCEPacketGenerator(env, flow, host=host, mtu=100, rto=0, priority=priority)
    call_at(env, 50, host.pause, 2)
    call_at(env, 300, host.resume, 2)
    env.run()
    assert link.rows == [
        (100, 0, 0),
        (200, 1, 0),
        (300, 1, 100),
        (400, 2, 0),
        (500, 0, 100),
        (600, 2, 100),
    ]


def test_credit_is_for_the_chosen_frame_even_if_another_packet_fits() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9, credit=Credit(3, 100))
    host.out = link = Link(env)
    for fid in (0, 1):
        flow = Flow(fid, "a", "b", size=200)
        RoCEPacketGenerator(env, flow, host=host, mtu=200, rto=0)
    host.tx.put(Packet(0, 100, 0, flow_id=2))
    env.run()
    assert link.rows == [(200, 0, 0)]
    assert host.senders[1].bytes_emitted == 0
    assert host.available_credits == 1
    host.refund(2)
    env.run()
    assert link.rows == [(200, 0, 0), (400, 1, 0), (500, 2, 0)]


def test_impossible_credit_pool_is_rejected_before_the_first_tick() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9, credit=Credit(1, 100))
    with pytest.raises(ValueError, match="credit"):
        RoCEPacketGenerator(env, Flow(0, 0, 1, size=101), host=host, mtu=500, rto=0)
    assert env.peek() == float("inf")
