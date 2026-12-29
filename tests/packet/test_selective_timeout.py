"""Selective recovery doubles the wait on timeout. A NACK costs no retry. Times are in ns."""

import pytest
import simpy

from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.roce_generator import SelectiveRoCE
from ns.packet.roce_sink import SelectiveAck, SelectiveNack, SelectiveRoCESink
from ns.packet.sink import PacketSink
from ns.utils.schedule import seconds, to_ns


def pair(limit: int = 8) -> SelectiveRoCE:
    """Fill the four-packet window. Supply the replies by hand."""
    env = simpy.Environment()
    a, b = Host(env, 100e9), Host(env, 100e9)
    a.out = PacketSink(env)
    sink = SelectiveRoCESink(env, host=b, size=40_000, mtu=4000, reorder_packets=4)
    sender = SelectiveRoCE(
        env, Flow(0, 0, 1, size=40_000), host=a, sink=sink, rto=seconds(30_000), retry_limit=limit
    )
    env.run(until=seconds(2000))
    assert sender.bytes_emitted == 16_000
    return sender


def state(sender: SelectiveRoCE) -> tuple[int, int | None, bool]:
    timer = sender.timer
    assert timer is not None
    deadline = None if timer.stopped else to_ns(timer.timer_expiry)
    return sender.retry_count, deadline, sender.exhausted


def test_1_three_expiries_double_the_wait_each_time() -> None:
    sender = pair()
    assert state(sender) == (0, 30_000, False)
    while not sender.timeouts:
        sender.env.step()
    assert list(sender._repairs) == [0, 4000, 8000, 12_000]
    assert state(sender) == (1, 90_000, False)
    sender.env.run(until=seconds(90_001))
    assert state(sender) == (2, 210_000, False)
    sender.env.run(until=seconds(210_001))
    assert state(sender) == (3, 450_000, False)


def test_2_the_eighth_expiry_repairs_and_the_ninth_gives_up() -> None:
    sender = pair()
    sender.env.run(until=seconds(7_650_000))
    assert state(sender) == (7, 7_650_000, False)
    sender.env.run(until=seconds(15_330_000))
    assert state(sender) == (8, 15_330_000, False)
    assert sender.retransmissions == 8 * 4
    assert sender.env.run(until=sender.action) is False
    assert to_ns(sender.env.now) == 15_330_000
    assert state(sender) == (8, None, True)
    assert not sender._repairs


@pytest.mark.parametrize("limit", [100_000, 2**32 - 1])
def test_3_no_cap_on_the_timeout(limit: int) -> None:
    sender = pair(limit)
    while sender.timeouts < 40:
        sender.env.step()
    assert state(sender) == (40, 65_970_697_666_530_000, False)


def after_two_expiries() -> SelectiveRoCE:
    sender = pair()
    sender.env.run(until=seconds(100_000))
    assert sender.snd_una == 0 and sender.bytes_emitted == 16_000
    assert not sender._repairs and not sender._acked
    return sender


def test_4_an_advancing_ack_resets_the_count_and_wait() -> None:
    sender = after_two_expiries()
    ack = SelectiveAck(0, 64, 0)
    ack.ack = 4000
    sender.put(ack)
    assert state(sender) == (0, 130_000, False)
    sender.env.run(until=seconds(130_001))
    assert state(sender) == (1, 190_000, False)


def test_5_an_ack_beyond_the_gap_leaves_the_timer_alone() -> None:
    sender = after_two_expiries()
    ack = SelectiveAck(0, 64, 8000)
    ack.ack = 0
    sender.put(ack)
    assert sender._acked == {8000}
    assert state(sender) == (2, 210_000, False)


def test_6_after_a_full_ack_the_next_frame_starts_the_first_timeout() -> None:
    sender = after_two_expiries()
    assert state(sender) == (2, 210_000, False)
    sender.host.pause(0)  # Hold frame 4 until 101 µs.
    ack = SelectiveAck(0, 64, 12_000)
    ack.ack = 16_000
    sender.put(ack)
    assert state(sender) == (0, None, False)
    frames: list[Packet] = []
    sender.on_frame = frames.append
    sender.env.run(until=seconds(101_000))
    sender.host.resume(0)
    sender.env.run(until=seconds(101_001))
    assert [frame.packet_id for frame in frames] == [16_000]
    assert state(sender) == (0, 131_000, False)


@pytest.mark.parametrize("target", [0, 8000])
def test_7_8_10_a_nack_restarts_the_same_wait_and_replaces_the_old_timer(target: int) -> None:
    sender = after_two_expiries()
    sender.put(SelectiveNack(0, 64, target))
    assert list(sender._repairs) == [target]
    assert state(sender) == (2, 220_000, False)
    sender.env.run(until=seconds(210_001))  # The cancelled deadline does nothing.
    assert state(sender) == (2, 220_000, False)
    assert sender.retransmissions == 2 * 4 + 1
    sender.env.run(until=seconds(220_001))
    assert state(sender) == (3, 460_000, False)


def test_9_five_nacks_do_not_spend_the_one_retry() -> None:
    sender = pair(limit=1)
    for now in (10_000, 11_000, 12_000, 13_000, 14_000):
        sender.env.run(until=seconds(now))
        sender.put(SelectiveNack(0, 64, 0))
    assert state(sender) == (0, 44_000, False)
    sender.env.run(until=seconds(44_000))
    assert sender.retransmissions == 5
    sender.env.run(until=seconds(44_001))
    assert state(sender) == (1, 104_000, False)
    assert sender.env.run(until=sender.action) is False
    assert to_ns(sender.env.now) == 104_000
    assert state(sender) == (1, None, True)
