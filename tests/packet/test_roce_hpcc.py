"""HPCC over Go-back-N, with byte offsets on the flow and INT bytes on the wire."""

import json

import networkx as nx
import pytest
import simpy

from ns.flow.flow import Flow
from ns.flow.hpcc import HPCC
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.packet.sink import PacketSink
from ns.scheduler.credit import Credit
from ns.scheduler.fifo import FIFOServer
from ns.topos.network import Network
from ns.utils.recorder import Tap
from ns.utils.schedule import call_at, seconds, to_ns
from scripts.days_reference import FIXTURES

LINK = 8_000_000_000  # One byte per ns.


@pytest.mark.parametrize("observe", [False, True])
def test_days_stamps_and_window_at_every_ack(observe: bool) -> None:
    env = simpy.Environment()
    path = [0, "a", "b", 1]
    graph = nx.path_graph(path)
    graph.add_nodes_from([0, 1], type="host")
    graph.add_nodes_from(["a", "b"], type="switch")
    graph["a"]["b"]["rate"] = LINK // 2
    net = Network(env, graph, LINK, delay=seconds(100), telemetry=True)
    net.route(0, path)
    a, b = net.hosts[0], net.hosts[1]
    cc = HPCC(5000, LINK, ai_bytes=100, target_ppm=900000, int_bytes_per_hop=8)
    sink = RoCESink(env, host=b, size=8000)
    sender = RoCEPacketGenerator(
        env,
        Flow(0, 0, 1, size=8000),
        host=a,
        mtu=1000,
        rto=30e-6,
        cc=cc,
        sink=sink,
    )
    expected = json.loads((FIXTURES / "hpcc.json").read_text())["observed"]
    replies = iter(expected["feedback"])

    def feedback(packet: Packet) -> None:
        row = next(replies)
        a.put(packet)
        assert packet.kind == "hpcc_ack" and packet.size == 80
        assert (to_ns(env.now), packet.uid) == (row["time_ns"], row["payload"])
        assert [hop[:3] for hop in packet.hops] == [
            (h["qlen_bytes"], h["ts_ns"], h["tx_bytes"]) for h in row["hops"]
        ]
        assert [hop[3:] for hop in packet.hops] == [(LINK // 2, 3), (LINK, 4)]
        assert sender.snd_una == cc.snd_una == row["snd_una"]
        assert sender.window == cc.cwnd == row["window_bytes"]
        assert sender.rate == cc.pacing_rate == row["current_rate_bps"]
        assert cc.smoothed_u_q32 == row["smoothed_u_q32"]
        assert cc.reference_window_bytes == row["reference_window_bytes"]
        assert cc.inc_stage == row["inc_stage"]

    net.wires["a", 0].out = Tap(feedback)
    while env.peek() < float("inf"):
        if observe:
            assert sender.frame_bytes >= 0 and cc.pacing_rate > 0
            assert cc.utilization >= 0 and sender.window > 0
        env.step()
    assert next(replies, None) is None
    assert sender.action.triggered and [to_ns(env.now)] == expected["last_ack_ns"]
    assert sink.bytes_delivered == sender.bytes_emitted == 8000
    assert sink.bytes_received[0] == 8128


def test_short_tail_nacks_the_gap_and_retry_waits_a_full_wire_mtu() -> None:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    port = FIFOServer(env, 10 * LINK, telemetry=True)
    a.out = port
    cc = HPCC(1000, LINK, int_bytes_per_hop=8)
    flow = Flow(0, 0, 1, size=150, path=[0, "s", 1])
    sink = RoCESink(env, host=b, size=150, ack_size=8)
    sender = RoCEPacketGenerator(
        env,
        flow,
        host=a,
        mtu=100,
        rto=0,
        cc=cc,
        sink=sink,
    )
    frames: list[Packet] = []
    replies: list[Packet] = []

    def lose_first(packet: Packet) -> None:
        frames.append(packet)
        if len(frames) > 1:
            b.put(packet)

    def echo(packet: Packet) -> None:
        replies.append(packet)
        a.put(packet)

    port.out, b.out = Tap(lose_first), Tap(echo)
    env.run()
    assert [(to_ns(p.time), p.packet_id, p.size) for p in frames] == [
        (0, 0, 108),
        (108, 100, 58),
        (216, 0, 108),
        (324, 100, 58),
    ]
    assert [(p.kind, p.ack) for p in replies] == [
        ("hpcc_nack", 0),
        ("hpcc_ack", 100),
        ("hpcc_ack", 150),
    ]
    for reply, frame in zip(replies, frames[1:], strict=True):
        assert reply.size == 16 and reply.is_roce_control
        assert reply.hops == frame.hops and len(reply.hops) == 1
        assert reply.sent_time == frame.time
    assert sender.retransmissions == 2 and sender.timeouts == 0
    assert cc.ai_bytes == 80
    assert sender.snd_una == sender.bytes_emitted == sink.bytes_delivered == 150
    assert sink.bytes_received[0] == 224


def reply(ack: int, timestamp: int, sent: int, queue: int = 0) -> Packet:
    packet = Packet(0, 64, 0)
    packet.kind = "hpcc_ack"
    packet.ack = ack
    packet.hops = ((queue, timestamp, sent, LINK),)
    return packet


def test_tick_stays_put_after_a_rate_increase_but_is_at_most_one_rtt_ahead() -> None:
    env = simpy.Environment()
    a = Host(env, LINK)
    a.out = sink = PacketSink(env)
    cc = HPCC(100, LINK // 2, ai_bytes=25)
    sender = RoCEPacketGenerator(
        env,
        Flow(0, 0, 1, size=300),
        host=a,
        mtu=100,
        rto=0,
        cc=cc,
    )
    call_at(env, 110, sender.put, reply(100, 30, 0, 10000))
    call_at(env, 310, sender.put, reply(200, 140, 100, 10000))
    while env.peek() <= seconds(310):
        env.step()
    # At 2 Gbit/s the third turn would be at 600. The tick is at 310 + RTT.
    assert sender.rate == LINK // 4 and env.peek() == seconds(410)
    stale = reply(100, 250, 120)
    stale.kind = "hpcc_nack"
    call_at(env, 350, sender.put, stale)
    while env.peek() <= seconds(350):
        env.step()
    assert sender.snd_una == sender.next_psn == 200
    assert sender.rate == LINK // 2 and env.peek() == seconds(410)
    env.run()
    assert [to_ns(t) for t in sink.packet_times[0]] == [0, 200, 410]


def test_final_ack_cancels_the_pending_retry_tick_and_timeout() -> None:
    env = simpy.Environment()
    a = Host(env, LINK)
    a.out = PacketSink(env)
    sender = RoCEPacketGenerator(
        env,
        Flow(0, 0, 1, size=100),
        host=a,
        mtu=100,
        rto=seconds(150),
        cc=HPCC(100, LINK // 2),
    )
    call_at(env, 180, sender.put, reply(100, 120, 0))
    env.run()
    assert sender.timeouts == 1 and not sender.retransmissions
    assert sender.action.triggered and to_ns(env.now) == 180


def test_lost_final_ack_retries_the_short_frame_on_the_original_pacing_clock() -> None:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    a.out = port = FIFOServer(env, LINK, telemetry=True)
    port.out = b
    sink = RoCESink(env, host=b, size=20)
    cc = HPCC(5000, LINK // 4, int_bytes_per_hop=8)
    sender = RoCEPacketGenerator(
        env,
        Flow(0, 0, 1, size=20, path=[0, "s", 1]),
        host=a,
        mtu=100,
        rto=seconds(180),
        cc=cc,
        sink=sink,
    )
    replies: list[Packet] = []

    def lose_first_ack(packet: Packet) -> None:
        replies.append(packet)
        if len(replies) > 1:
            a.put(packet)

    b.out = Tap(lose_first_ack)
    env.run()
    # Timeouts at 180 and 360 preserve the turn at 4 * (100 + 8) ns.
    # The timer fires again at 540. The duplicate ACK cancels the next turn.
    assert [to_ns(t) for t in sink.packet_times[0]] == [0, 432]
    assert [p.hops[0][:3] for p in replies] == [(0, 28, 0), (0, 460, 28)]
    assert sender.timeouts == 3 and sender.retransmissions == 1
    assert sender.snd_una == sink.bytes_delivered == 20
    assert sink.bytes_received[0] == 56 and to_ns(env.now) == 560


def test_a_rate_cut_delays_service_when_the_original_tick_fires() -> None:
    env = simpy.Environment()
    a = Host(env, LINK)
    a.out = sink = PacketSink(env)
    cc = HPCC(400, LINK // 2, ai_bytes=10)
    sender = RoCEPacketGenerator(
        env,
        Flow(0, 0, 1, size=200),
        host=a,
        mtu=100,
        rto=0,
        cc=cc,
    )
    call_at(env, 110, sender.put, reply(0, 10, 0, 10000))
    call_at(env, 150, sender.put, reply(100, 60, 100, 10000))
    while env.peek() <= seconds(150):
        env.step()
    assert sender.rate == 1_080_000_000 and env.peek() == seconds(200)
    env.step()
    assert env.peek() == seconds(600)  # Still more than a base RTT to go.
    env.run()
    assert [to_ns(t) for t in sink.packet_times[0]] == [0, 741]


def test_a_rate_cut_does_not_take_away_a_turn_already_waiting_at_the_card() -> None:
    env = simpy.Environment()
    a = Host(env, LINK)
    a.out = sink = PacketSink(env)
    sender = RoCEPacketGenerator(
        env,
        Flow(0, 0, 1, size=300),
        host=a,
        mtu=100,
        rto=0,
        cc=HPCC(400, LINK // 2, ai_bytes=10),
    )
    call_at(env, 100, a.pause, 0)
    call_at(env, 110, sender.put, reply(0, 10, 0, 10000))
    # The tick at 200 wins a place on the paused card before the rate cut.
    call_at(env, 250, sender.put, reply(100, 60, 100, 10000))
    call_at(env, 300, a.resume, 0)
    call_at(env, 450, sender.put, reply(200, 60, 100, 10000))
    env.run()
    # The second frame leaves on resume. Only the next gap uses the new rate.
    assert [to_ns(t) for t in sink.packet_times[0]] == [0, 300, 1041]


def test_unstamped_data_is_a_wiring_error() -> None:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    a.out, b.out = b, a
    sink = RoCESink(env, host=b, size=100)
    RoCEPacketGenerator(
        env,
        Flow(0, 0, 1, size=100),
        host=a,
        mtu=100,
        rto=0,
        cc=HPCC(1000, LINK),
        sink=sink,
    )
    with pytest.raises(ValueError, match="telemetry=True"):
        env.run()
    assert sink.bytes_delivered == 0


def test_two_stamping_stages_in_one_output_are_a_wiring_error() -> None:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    a.out = first = FIFOServer(env, LINK, telemetry=True)
    first.out = second = FIFOServer(env, LINK, telemetry=True)
    second.out, b.out = b, a
    RoCEPacketGenerator(
        env,
        Flow(0, 0, 1, size=100, path=[0, "switch", 1]),
        host=a,
        mtu=100,
        rto=0,
        cc=HPCC(1000, LINK),
        sink=RoCESink(env, host=b, size=100),
    )
    with pytest.raises(ValueError, match="2 telemetry stamps for 1 switches.*exactly one stage"):
        env.run()


def test_incomplete_telemetry_cannot_advance_the_sender() -> None:
    env = simpy.Environment()
    a = Host(env, LINK)
    a.out = PacketSink(env)
    cc = HPCC(1000, LINK)
    sender = RoCEPacketGenerator(
        env,
        Flow(0, 0, 1, size=100, path=[0, "a", "b", 1]),
        host=a,
        mtu=100,
        rto=0,
        cc=cc,
    )
    env.run()
    with pytest.raises(ValueError, match="telemetry=True"):
        sender.put(reply(100, 120, 0))  # Only one of the two switches stamped.
    assert sender.snd_una == cc.snd_una == 0
    assert not sender.action.triggered


def test_credits_must_cover_telemetry_even_for_a_single_short_frame() -> None:
    env = simpy.Environment()
    a = Host(env, LINK, credit=Credit(1, 100))
    flow = Flow(0, 0, 1, size=93, path=[0, "s", 1])
    with pytest.raises(ValueError, match="credits"):
        RoCEPacketGenerator(
            env,
            flow,
            host=a,
            mtu=100,
            rto=0,
            cc=HPCC(1000, LINK, int_bytes_per_hop=8),
        )
    assert env.peek() == float("inf")


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"base_rtt_ns": 0}, "base_rtt_ns"),
        ({"base_rtt_ns": 1, "max_rate": 1000}, "window"),
        ({"max_rate": 0}, "rate"),
        ({"min_rate": LINK + 1}, "min_rate"),
        ({"max_stage": 0}, "max_stage"),
        ({"target_ppm": 1000001}, "target_ppm"),
        ({"mtu": 0}, "mtu"),
        ({"ai_bytes": 0}, "ai_bytes"),
        ({"int_bytes_per_hop": -1}, "int_bytes_per_hop"),
    ],
)
def test_invalid_controller(params: dict[str, int], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        HPCC(**{"base_rtt_ns": 1000, "max_rate": LINK, **params})


def test_reject_conflicting_or_unreachable_settings_before_registration() -> None:
    env = simpy.Environment()
    a, b = Host(env, LINK), Host(env, LINK)
    flow = Flow(0, 0, 1, size=200)

    def pair(
        cc: HPCC,
        *,
        rate: int | None = None,
        window: int = 0,
        variable_window: bool = False,
        cadence: int = 1,
    ) -> None:
        sink = RoCESink(env, host=b, size=200, ack_every_packets=cadence)
        RoCEPacketGenerator(
            env,
            flow,
            host=a,
            mtu=100,
            rto=0,
            cc=cc,
            sink=sink,
            rate=rate,
            window=window,
            variable_window=variable_window,
        )

    cc = HPCC(1000, LINK)
    with pytest.raises(ValueError, match="rate"):
        pair(cc, rate=LINK)
    with pytest.raises(ValueError, match="window"):
        pair(cc, window=100)
    with pytest.raises(ValueError, match="window"):
        pair(cc, variable_window=True)
    with pytest.raises(ValueError, match="telemetry=True.*path"):
        pair(HPCC(1000, LINK, int_bytes_per_hop=1))
    with pytest.raises(ValueError, match="window"):
        pair(cc, cadence=2)  # The minimum window is only 12 bytes.
    assert env.peek() == float("inf") and not a.senders and not b.receivers
    pair(cc)
    with pytest.raises(ValueError, match="fresh"):
        pair(cc)
