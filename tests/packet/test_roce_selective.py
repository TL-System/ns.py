"""Selective RoCE as seen at the two ends of the link."""

import pytest
import simpy

from ns.flow.dcqcn import DCQCN
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_selective import SelectiveAck, SelectiveRoCE, SelectiveRoCESink
from ns.packet.roce_sink import RoCESink
from ns.packet.sink import PacketSink
from ns.port.port import Port
from ns.scheduler.fifo import FIFOServer
from ns.utils.recorder import Tap
from ns.utils.schedule import call_at, seconds, to_ns


def data(psn: int, size: int = 100, *, marked: bool = False) -> Packet:
    packet = Packet(0, size, psn, src="a", dst="b", flow_id=4)
    packet.kind = "roce_data"
    packet.ce = marked
    return packet


def test_gap_closure_duplicates_and_both_window_edges() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    sink = SelectiveRoCESink(env, host=host, size=450, mtu=100, reorder_packets=3)
    replies: list[SelectiveAck] = []
    host.out = Tap(replies.append)
    sink.put(data(300))  # At the upper edge. No ACK and no buffering.
    sink.put(data(200, marked=True))
    sink.put(data(200))
    sink.put(data(0))
    assert sink.bytes_delivered == 100
    sink.put(data(100))
    assert sink.bytes_delivered == 300
    sink.put(data(400, 50))
    sink.put(data(300))
    sink.put(data(100))  # Four packets behind the short final frame's ACK.
    sink.put(data(200))  # Exactly three packets behind it.
    env.run()
    assert sink.packets_received[4] == 9
    assert sink.bytes_delivered == 450
    assert [(p.packet_id, p.ack, p.sack) for p in replies] == [
        (200, 0, {200}), (200, 0, {200}), (0, 100, {200}),
        (100, 300, set()), (400, 300, {400}), (300, 450, set()),
        (200, 450, set()),
    ]
    assert replies[0].ece and not replies[1].ece
    assert all(p.is_roce_control and not p.ce and not p.ect for p in replies)
    assert all((p.src, p.dst, p.flow_id, p.size) == ("b", "a", 4, 64) for p in replies)


def test_each_report_keeps_its_own_trigger_relative_64_packet_slice() -> None:
    env = simpy.Environment()
    sink = SelectiveRoCESink(
        env, host=Host(env, 8e9), size=9000, mtu=100, reorder_packets=90,
    )
    replies: list[SelectiveAck] = []
    sink.out = Tap(replies.append)
    for psn in (100, 200, 6400, 6500, 6600, 0):
        sink.put(data(psn))
    assert [p.sack for p in replies] == [
        {100}, {100, 200}, {100, 200, 6400}, {200, 6400, 6500},
        {6400, 6500, 6600}, {6400, 6500, 6600},
    ]
    assert replies[-1].ack == 300


@pytest.mark.parametrize(("psn", "size"), [(-100, 100), (1, 100), (0, 99), (200, 51)])
def test_receiver_requires_aligned_whole_frames(psn: int, size: int) -> None:
    env = simpy.Environment()
    sink = SelectiveRoCESink(env, host=Host(env, 8e9), size=250, mtu=100)
    with pytest.raises(ValueError, match="frame"):
        sink.put(data(psn, size))
    assert sink.bytes_delivered == 0


@pytest.mark.parametrize(
    ("size", "mtu", "reorder", "ack", "name"),
    [
        (0, 100, 1, 32, "size"), (100, 0, 1, 32, "mtu"),
        (100, 100, 0, 32, "reorder_packets"), (100, 100, 32641, 32, "reorder_packets"),
        (100, 100, 1, 31, "ack_size"),
    ],
)
def test_invalid_receiver_settings(
    size: int, mtu: int, reorder: int, ack: int, name: str,
) -> None:
    env = simpy.Environment()
    with pytest.raises(ValueError, match=name):
        SelectiveRoCESink(
            env, host=Host(env, 8e9), size=size, mtu=mtu,
            reorder_packets=reorder, ack_size=ack,
        )


def test_one_repair_after_a_drop_in_a_shared_buffer() -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    a.out = port = Port(env, 0, qlimit=2, zero_downstream_buffer=True)
    port.out = fifo = FIFOServer(env, 4e9, zero_buffer=True)
    fifo.out, b.out = b, a
    sink = SelectiveRoCESink(env, host=b, size=400, mtu=100, reorder_packets=4)
    sender = SelectiveRoCE(
        env, Flow(0, 0, 1, size=400), host=a, sink=sink, rto=1e-6,
    )
    frames: list[Packet] = []
    sender.on_frame = frames.append
    env.run(until=seconds(250))
    assert port.byte_size == 200 and fifo.total_packets() == 1
    env.run(until=seconds(800))
    assert port.packets_dropped == 1 and port.byte_size == 0
    assert sink.bytes_delivered == sender.snd_una == 200
    assert sink.bytes_received[0] == 300 and not sender.action.triggered
    assert env.run(until=sender.action) is True
    assert to_ns(env.now) == 1928
    assert [(to_ns(p.time), p.packet_id, p.uid) for p in frames] == [
        (0, 0, 1), (100, 100, 2), (200, 200, 3), (300, 300, 4), (1564, 200, 5),
    ]
    assert sender.timeouts == sender.retransmissions == 1
    assert sender.snd_una == sink.bytes_delivered == sender.bytes_emitted == 400
    assert port.packet_count == 0 and port.store.items == []
    env.run()  # Stopping the timer must not leave a future wakeup.
    assert to_ns(env.now) == 1928


def test_reordered_reports_cancel_repairs_and_never_remove_evidence() -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    a.out = PacketSink(env)
    sink = SelectiveRoCESink(env, host=b, size=450, mtu=100)
    sender = SelectiveRoCE(
        env, Flow(4, 0, 1, size=450), host=a, sink=sink, rto=seconds(500),
    )
    frames: list[Packet] = []
    sender.on_frame = frames.append
    replies: list[SelectiveAck] = []
    sink.out = Tap(replies.append)
    env.run(until=seconds(480))
    for psn in (100, 300, 200):
        sink.put(data(psn))
    # Lose the ACK for 300. A newer SACK covers it. Delay the first report
    # until a repair is already on the wire. No ACK advances the frontier.
    call_at(env, 530, sender.put, replies[2])
    call_at(env, 540, sender.put, replies[0])
    env.run(until=seconds(700))
    assert [(to_ns(p.time), p.packet_id, p.size) for p in frames[5:]] == [
        (500, 0, 100), (600, 400, 50),
    ]
    assert sender.timeouts == 1 and sender.retry_count == 1
    assert sender.snd_una == 0 and sender.bytes_emitted == 450


@pytest.mark.parametrize(("window", "reorder"), [(0, 2), (101, 10)])
def test_repair_precedes_new_data_and_bypasses_both_limits(
    window: int, reorder: int,
) -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    sink = SelectiveRoCESink(env, host=b, size=350, mtu=100, reorder_packets=reorder)
    sender = SelectiveRoCE(
        env, Flow(0, 0, 1, size=350), host=a, sink=sink, window=window,
        rto=seconds(500),
    )
    a.out = Tap(lambda p: b.put(p) if p.uid != 1 else None)
    b.out = a
    frames: list[Packet] = []
    sender.on_frame = frames.append
    env.run()
    assert [(to_ns(p.time), p.packet_id) for p in frames] == [
        (0, 0), (100, 100), (500, 0), (664, 200), (764, 300),
    ]
    assert sender.snd_una == 350 and sender.retry_count == 0


def test_exhaustion_stops_a_paced_flow_and_ignores_late_acks() -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    a.out = b
    b.pause(0)
    b.out = a
    sink = SelectiveRoCESink(env, host=b, size=300, mtu=100)
    sender = SelectiveRoCE(
        env, Flow(0, 0, 1, size=300), host=a, sink=sink, rate=1e9,
        retry_limit=2, rto=seconds(200),
    )
    # The next turn (800 ns) is later than all three timeout instants.
    assert env.run(until=sender.action) is False
    assert to_ns(env.now) == 600 and sender.exhausted
    assert sender.retry_count == 2 and sender.timeouts == 3
    assert sender.retransmissions == 0
    env.run()
    assert to_ns(env.now) == 600
    b.resume(0)
    env.run()
    assert sender.snd_una == 0 and sender.bytes_emitted == 100


@pytest.mark.parametrize("rto", [163, 164, 165])
def test_ack_beats_a_tied_timeout_and_stops_further_retries(rto: int) -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    a.out, b.out = b, a
    sink = SelectiveRoCESink(env, host=b, size=100, mtu=100)
    sender = SelectiveRoCE(
        env, Flow(0, 0, 1, size=100), host=a, sink=sink, rto=seconds(rto),
    )
    assert env.run(until=sender.action) is True
    assert to_ns(env.now) == 164
    env.run()
    assert sender.timeouts == sender.retransmissions == int(rto == 163)
    assert sink.bytes_delivered == sender.snd_una == 100


def test_lost_last_ack_is_repaired_after_previous_loss_used_the_retry_limit() -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    a.out = Tap(lambda p: b.put(p) if p.uid != 1 else None)
    b.out = Tap(lambda p: a.put(p) if p.uid != 1 else None)
    sink = SelectiveRoCESink(env, host=b, size=150, mtu=100, reorder_packets=1)
    sender = SelectiveRoCE(
        env, Flow(0, 0, 1, size=150), host=a, sink=sink,
        rto=seconds(500), retry_limit=1,
    )
    env.run()
    assert sink.packet_sizes[0] == [100, 50, 50]
    assert not sender.exhausted and sender.snd_una == 150
    assert sender.timeouts == sender.retransmissions == 2


def test_no_timeout_wakeup_between_slow_paced_frames() -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    a.out, b.out = b, a
    sink = SelectiveRoCESink(env, host=b, size=200, mtu=100)
    sender = SelectiveRoCE(
        env, Flow(0, 0, 1, size=200), host=a, sink=sink, rate=1e9,
        rto=seconds(200),
    )
    while env.peek() <= seconds(180):
        env.step()
    assert sender.snd_una == 100
    assert to_ns(env.peek()) == 800  # Only the next pacing tick can do work.
    env.run()
    assert to_ns(env.now) == 964 and sender.snd_una == 200


def nack(target: int) -> Packet:
    packet = Packet(0, 64, 0)
    packet.kind = "roce_selective_nack"
    packet.ack = target
    return packet


def test_targeted_nacks_are_ordered_and_only_the_first_gap_costs_a_retry() -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    a.out = PacketSink(env)
    sink = SelectiveRoCESink(env, host=b, size=350, mtu=100)
    sender = SelectiveRoCE(
        env, Flow(0, 0, 1, size=350), host=a, sink=sink,
        rto=seconds(800), retry_limit=1,
    )
    frames: list[Packet] = []
    sender.on_frame = frames.append
    for when, psn in [(310, 300), (320, 0), (330, 0), (340, 100)]:
        call_at(env, when, sender.put, nack(psn))
    call_at(env, 650, sender.put, nack(0))
    env.run()
    assert sender.exhausted and sender.retry_count == 1 and sender.timeouts == 0
    assert [(to_ns(p.time), p.packet_id) for p in frames[4:]] == [
        (400, 0), (500, 100), (600, 300),
    ]
    assert to_ns(env.now) == 650


@pytest.mark.parametrize("by_timeout", [True, False])
def test_exhaustion_freezes_dcqcn_and_releases_a_paused_turn(by_timeout: bool) -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    a.out = PacketSink(env)
    sink = SelectiveRoCESink(env, host=b, size=200, mtu=100)
    cc = DCQCN(8e9, g=0, rate_decrease_interval_ns=199)
    sender = SelectiveRoCE(
        env, Flow(0, 0, 1, size=200), host=a, sink=sink, cc=cc,
        rto=seconds(200 if by_timeout else 400), retry_limit=1,
    )
    marked = nack(0)
    marked.ece = True
    call_at(env, 120, sender.put, marked)
    call_at(env, 220, a.pause, 0)
    if not by_timeout:
        call_at(env, 320, sender.put, marked)
    call_at(env, 500, a.resume, 0)
    env.run()
    assert sender.exhausted and not sender.waiting
    # The cut due at 320 precedes a timeout, but follows an arriving NACK.
    assert sender.rate == cc.rate == (4_000_000_000 if by_timeout else 8_000_000_000)
    assert sender.retransmissions == 1


def test_reading_sender_and_sink_between_events_leaves_the_trace_unchanged() -> None:
    def run(monitor: bool) -> list[tuple[int, int, int]]:
        env = simpy.Environment()
        a, b = Host(env, 8e9), Host(env, 8e9)
        cc = DCQCN(8e9, g=0, rate_decrease_interval_ns=99)
        sink = SelectiveRoCESink(env, host=b, size=950, mtu=100)
        sender = SelectiveRoCE(
            env, Flow(0, 0, 1, size=950), host=a, sink=sink, cc=cc,
            rto=seconds(500), window=501, variable_window=True,
        )
        rows: list[tuple[int, int, int]] = []

        def deliver(p: Packet) -> None:
            rows.append((to_ns(p.time), p.packet_id, sender.rate))
            if p.uid != 2:
                p.ce = p.uid == 1
                b.put(p)

        a.out, b.out = Tap(deliver), a
        while env.peek() < float("inf"):
            if monitor:
                assert sender.frame_bytes >= 0 and 0 <= cc.alpha <= 1
                assert sender.snd_una <= sink.bytes_delivered <= sender.bytes_emitted
                assert sender.action.triggered == (sender.snd_una == 950)
            env.step()
        assert sender.snd_una == 950 and sender.retransmissions == 1
        return rows

    assert run(True) == run(False)


def test_mismatched_ends_fail_before_registration_or_on_misrouted_feedback() -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    flow = Flow(0, 0, 1, size=100)
    b.receivers.update({
        1: RoCESink(env, host=b, size=100),
        2: SelectiveRoCESink(env, host=b, size=100, mtu=100),
    })
    with pytest.raises(ValueError, match="SelectiveRoCESink"):
        SelectiveRoCE(env, flow, host=a, sink=b.receivers[1], rto=1e-6)
    with pytest.raises(ValueError, match="Go-back-N"):
        RoCEPacketGenerator(env, flow, host=a, sink=b.receivers[2], mtu=100, rto=1e-6)
    assert not a.senders and env.peek() == float("inf")
    sender = RoCEPacketGenerator(env, flow, host=a, mtu=100, rto=1e-6)
    with pytest.raises(ValueError, match="selective"):
        sender.put(SelectiveAck(0, 64, 0))


def test_invalid_sender_and_reused_endpoints_reserve_no_card_turns() -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    flow = Flow(0, 0, 1, size=100)
    sink = SelectiveRoCESink(env, host=b, size=100, mtu=100)
    with pytest.raises(ValueError, match="rto"):
        SelectiveRoCE(env, flow, host=a, sink=sink, rto=0)
    with pytest.raises(ValueError, match="retry_limit"):
        SelectiveRoCE(env, flow, host=a, sink=sink, rto=1e-6, retry_limit=0)
    with pytest.raises(ValueError, match="size"):
        SelectiveRoCE(env, Flow(0, 0, 1, size=200), host=a, sink=sink, rto=1e-6)
    with pytest.raises(ValueError, match="hosts"):
        SelectiveRoCE(env, flow, host=b, sink=sink, rto=1e-6)
    with pytest.raises(ValueError, match="environment"):
        SelectiveRoCESink(simpy.Environment(), host=b, size=100, mtu=100)
    assert not a.senders and not b.receivers and env.peek() == float("inf")
    sender = SelectiveRoCE(env, flow, host=a, sink=sink, rto=1e-6)
    with pytest.raises(ValueError, match="flow ID"):
        other = SelectiveRoCESink(env, host=b, size=100, mtu=100)
        SelectiveRoCE(env, flow, host=a, sink=other, rto=1e-6)
    with pytest.raises(ValueError, match="sink"):
        SelectiveRoCE(env, Flow(1, 0, 1, size=100), host=a, sink=sink, rto=1e-6)
    assert a.senders == {0: sender} and b.receivers == {0: sink}
