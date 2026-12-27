"""Swift sender windows in Q16.16 packets, integer nanosecond delays and gaps."""

import json
from pathlib import Path

import pytest

from ns.flow.swift import Swift

ONE = 1 << 16


def test_cumulative_ack_and_target_equality_grow_the_fabric_window() -> None:
    cc = Swift(initial_cwnd=4, hops=1)
    cc.on_ack(now_ns=26000, delay_ns=26000, ack=4000)
    assert (cc.cwnd, cc.target_delay) == (5, 26000)  # four packets at 1/4 each
    cc.on_ack(52000, delay_ns=26000, ack=5000)
    assert cc.fcwnd_q16 == 5 * ONE + ONE // 5
    assert cc.allowed_packets == 5


def test_smoothed_delay_triggers_cut_with_floor_at_each_step() -> None:
    cc = Swift(initial_cwnd=4)
    cc.on_ack(20000, delay_ns=20000, ack=0)
    cc.on_ack(160000, delay_ns=140000, ack=1000)
    # The EWMA reaches 50 µs. Q16 beta is 52429, so the cut is 26214.
    assert cc.smoothed_delay_ns == 50000
    assert cc.fcwnd_q16 == 4 * (ONE - 26214)
    assert cc.gap == 0


def test_fractional_window_uses_current_rtt_and_rounds_gap_up() -> None:
    cc = Swift(ema_alpha=1, initial_cwnd=0.75)
    cc.on_ack(110000, delay_ns=100000, rtt_ns=100001)
    assert (cc.cwnd, cc.allowed_packets) == (0.375, 1)
    assert cc.gap == 266670  # ceil(100001 * 8 / 3)
    cc.on_ack(400000, delay_ns=10000)
    assert (cc.cwnd, cc.gap) == (1.375, 0)  # full additive step below one packet


def test_rtt_guard_is_shared_by_delay_and_loss_and_holds_do_not_restart_it() -> None:
    cc = Swift(initial_cwnd=8, ema_alpha=1)
    cc.on_ack(125000, delay_ns=100000, rtt_ns=125000)
    assert cc.cwnd == 4
    cc.on_ack(187500, delay_ns=12500, rtt_ns=125000, kind="nack")
    assert cc.cwnd == 4
    cc.on_ack(250000, delay_ns=12500, rtt_ns=125000, kind="nack")
    assert cc.cwnd == 2  # exactly one RTT since the actual cut
    cc.on_ack(500000, delay_ns=50000, rtt_ns=125000, kind="nack")
    assert cc.fcwnd_q16 == 78644  # delay cut only, no second loss cut


def test_advancing_nack_grows_before_loss_cut() -> None:
    cc = Swift(initial_cwnd=2)
    cc.on_ack(25000, delay_ns=25000, ack=2000, kind="nack")
    assert (cc.cwnd, cc.snd_una) == (1.5, 2000)


def test_nic_uses_occupancy_and_can_reverse_direction_within_an_rtt() -> None:
    cc = Swift(initial_cwnd=3)
    cc.on_ack(20000, delay_ns=20000, rx_level=24)
    # NIC cut is (24 - 16) / 24. The fabric sees no congestion.
    assert cc.ncwnd_q16 == 3 * (ONE - ONE // 3)
    assert cc.fcwnd_q16 == 3 * ONE + ONE // 3
    cc.on_ack(20001, delay_ns=20000, rx_level=0, ack=1000)  # duplicate
    assert cc.ncwnd_q16 == 3 * (ONE - ONE // 3) + ONE
    cc.on_ack(20002, delay_ns=20000, rx_level=0, ack=1000)
    assert cc.ncwnd_q16 == 3 * (ONE - ONE // 3) + ONE


def test_resource_nack_cuts_only_nic_and_respects_direction_guard() -> None:
    cc = Swift(initial_cwnd=1)
    for now, expected in [(20000, 0.5), (20001, 0.5), (40000, 0.25)]:
        cc.on_ack(now, delay_ns=20000, kind="resource_nack", rx_level=31)
        assert cc.fcwnd_q16 == ONE
        assert cc.cwnd == expected
    assert cc.gap == 80000


def test_timeout_streak_and_feedback_reset() -> None:
    cc = Swift(initial_cwnd=16, min_rto_ns=60000)
    cc.on_ack(50000, delay_ns=20000, rtt_ns=50000, ack=0)
    for i in range(1, 5):
        cc.on_timeout(i * 200000)
        assert (cc.cwnd, cc.rto_ns) == (8, 100000)
    cc.on_timeout(1_000_000)
    assert cc.fcwnd_q16 == 66  # round(0.001 * 65536) packets
    assert cc.gap == (50000 * ONE + 65) // 66
    cc.on_ack(1_100_000, delay_ns=10000, kind="nack")
    assert cc.retransmit_count == 0


def test_timeout_without_sample_has_no_gap_and_respects_rto_floor() -> None:
    cc = Swift(min_rto_ns=50000)
    cc.on_timeout(now_ns=50000)
    assert (cc.cwnd, cc.gap, cc.rto_ns) == (0.5, 0, 50000)


def test_default_ack_stops_at_short_last_packet_and_preserves_the_gap() -> None:
    cc = Swift(mtu=1000, total_bytes=1500)
    cc.on_ack(100000, delay_ns=100000)
    assert (cc.snd_una, cc.cwnd, cc.gap) == (1000, 0.5, 200000)
    cc.on_ack(330000, delay_ns=20000, rtt_ns=30000)
    assert (cc.snd_una, cc.cwnd, cc.gap) == (1500, 0.5, 200000)
    assert (cc.smoothed_delay_ns, cc.smoothed_rtt_ns) == (80000, 82500)


@pytest.mark.parametrize(
    "window, target", [(0.25, 40000), (1, 32000), (1.24, 32000), (4, 28000)]
)
def test_hop_and_inverse_square_root_flow_scaling(window: float, target: int) -> None:
    cc = Swift(
        hops=3,
        flow_scale_ns=12000,
        min_cwnd=0.25,
        max_cwnd=4,
        initial_cwnd=window,
    )
    # Windows from 1 to just under 1.25 use the same bin. Its adder
    # is 12000 * (1 - 1/2) / (2 - 1/2) = 4000 ns.
    assert cc.target_delay == target


def test_increasing_delay_never_increases_the_resulting_window() -> None:
    windows = []
    for delay in (10000, 25000, 30000, 50000, 100000, 1_000_000):
        cc = Swift(initial_cwnd=4)
        cc.on_ack(1_000_000, delay_ns=delay)
        windows.append(cc.cwnd_q16)
    assert windows == sorted(windows, reverse=True)
    assert windows[0] > windows[-1] == 2 * ONE


def test_clear_path_recovers_to_the_maximum() -> None:
    cc = Swift(initial_cwnd=4, max_cwnd=4)
    cc.on_ack(20000, delay_ns=20000, kind="nack")
    assert cc.cwnd == 2
    for i in range(2, 12):
        cc.on_ack(i * 20000, delay_ns=20000)
    assert (cc.cwnd, cc.gap) == (4, 0)


def test_days_trace_includes_stale_duplicate_and_completing_acks() -> None:
    # Days fa99eb3, swift::on_feedback and on_timeout. Stamp times are ns.
    cc = Swift(
        initial_cwnd=4,
        total_bytes=13500,
        min_rto_ns=60000,
        hops=3,
        flow_scale_ns=12000,
    )
    cc.on_ack(60000, 28000, ack=4000, rtt_ns=34000, rx_level=5)
    assert (cc.fcwnd_q16, cc.ncwnd_q16, cc.target_delay) == (327680, 327680, 28158)
    cc.on_ack(120000, 54231, ack=5000, rtt_ns=57000, rx_level=26)
    assert (cc.fcwnd_q16, cc.ncwnd_q16, cc.target_delay) == (279140, 201650, 28178)
    cc.on_ack(130000, 29372, ack=5000, rtt_ns=32002, rx_level=21, kind="nack")
    assert (cc.smoothed_rtt_ns, cc.smoothed_delay_ns) == (37813, 33260)
    cc.on_ack(163000, 28293, ack=7000, rtt_ns=32154, rx_level=31, kind="resource_nack")
    cc.on_ack(174000, 70000, ack=6000, rtt_ns=70000, rx_level=31)  # stale
    assert (cc.smoothed_rtt_ns, cc.smoothed_delay_ns) == (36398, 32018)
    assert (cc.fcwnd_q16, cc.ncwnd_q16) == (252361, 100825)
    cc.on_ack(190000, 20001, ack=7000, rtt_ns=25003, rx_level=11)  # duplicate
    assert (cc.fcwnd_q16, cc.ncwnd_q16) == (246642, 166361)
    for t in range(300000, 800000, 100000):
        cc.on_timeout(t)
    assert (cc.fcwnd_q16, cc.rto_ns, cc.gap) == (66, 67098, 33313141)
    cc.on_ack(800000, 523, ack=12000, rtt_ns=1002)
    assert (cc.fcwnd_q16, cc.ncwnd_q16, cc.gap) == (327746, 231897, 0)
    cc.on_ack(900000, 21559, ack=13500, rtt_ns=29012, rx_level=31)  # short last packet
    cc.on_ack(910000, 25000, ack=13500, rtt_ns=30003, rx_level=29)
    assert (cc.fcwnd_q16, cc.ncwnd_q16, cc.gap) == (327746, 231897, 0)
    assert (cc.smoothed_rtt_ns, cc.smoothed_delay_ns) == (26312, 21807)


def test_days_scalar_swift_feedback() -> None:
    path = Path(__file__).parents[1] / "reference/days/swift.json"
    observed = json.loads(path.read_text())["observed"]
    packets = {p["payload"]: p for p in observed["packets"]}
    cc = Swift(
        total_bytes=5000,
        base_target_ns=1500,
        hop_ns=0,
        initial_cwnd=2,
        min_rto_ns=30000,
    )
    # ACKs depart immediately and the NIC stays below target in this fixture.
    for row in observed["feedback"]:
        packet = packets[row["payload"]]
        now = row["time_ns"]
        cc.on_ack(now, now - packet["t1_ns"], ack=packet["acknowledgment"])
        assert cc.snd_una == row["snd_una"]
        assert cc.fcwnd_q16 == row["fcwnd_q16"]
        assert cc.ncwnd_q16 == row["ncwnd_q16"]
        assert cc.gap == row["inter_packet_gap_ns"]
        assert cc.smoothed_rtt_ns == row["smoothed_rtt_ns"]
        assert cc.smoothed_delay_ns == row["smoothed_delay_ns"]
