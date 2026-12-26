"""HPCC Algorithm 1. The example link carries one byte per nanosecond."""

import json
from pathlib import Path

import pytest

from ns.flow.hpcc import HPCC

LINK = 8_000_000_000
ONE = 1 << 32


def test_first_ack_seeds_counters_and_default_increase_is_one_mtu() -> None:
    cc = HPCC(base_rtt=10000, max_rate=LINK, mtu=750)
    cc.on_ack(10000, ack=1, next_seq=3, hops=[(12000, 0, 100, LINK)])
    assert (cc.utilization, cc.cwnd, cc.pacing_rate) == (1, 10000, LINK)

    cc.on_ack(20000, 2, 4, [(10000, 10000, 10100, LINK)])
    # One BDP transmitted and one queued. Flooring the 95% target in Q32
    # makes the scaled window just under 4750 bytes, before adding the MTU.
    assert cc.smoothed_u_q32 == 2 * ONE
    assert cc.cwnd == 4749 + 750
    assert cc.pacing_rate == 4_399_200_000


def test_busiest_links_own_time_and_minimum_queue_determine_weight() -> None:
    cc = HPCC(10000, LINK, target_ppm=900000, ai_bytes=500)
    cc.on_ack(10000, 1, 3, [(20000, 0, 0, LINK), (5000, 0, 0, LINK // 2)])
    cc.on_ack(30000, 2, 4, [(1000, 10000, 8000, LINK), (9000, 5000, 2500, LINK // 2)])
    # Hop 1 reports 0.1 + 0.8, hop 2 reports 1 + 1. The latter's 5 µs
    # interval gives it weight 1/2 even though the ACKs are 20 µs apart.
    assert cc.smoothed_u_q32 == 3 * ONE // 2
    assert (cc.cwnd, cc.pacing_rate) == (6499, 5_199_200_000)


def test_equal_load_keeps_the_first_hops_interval() -> None:
    cc = HPCC(10000, LINK)
    cc.on_ack(0, 1, 1, [(10000, 0, 0, LINK)] * 2)
    cc.on_ack(10000, 2, 2, [(10000, 2500, 2500, LINK), (10000, 10000, 10000, LINK)])
    assert cc.smoothed_u_q32 == 5 * ONE // 4


def test_fast_updates_do_not_compound_a_cut_in_one_flight() -> None:
    cc = HPCC(10000, LINK, target_ppm=900000, ai_bytes=500)
    windows = []
    for i, ack in enumerate((1, 2, 4, 5, 6)):
        t = i * 20000
        cc.on_ack(t, ack, ack + 3, [(10000, t, t, LINK)])
        windows.append(cc.cwnd)
    # ACK 4 equals the first boundary. ACK 5 commits the cut, and only
    # ACK 6 computes from the new reference window.
    assert windows == [10000, 4999, 4999, 4999, 2749]


def test_five_additive_steps_then_multiplicative_recovery_to_line_rate() -> None:
    cc = HPCC(10000, LINK, ai_bytes=500)
    cc.on_ack(0, 1, 1, [(10000, 0, 0, LINK)])
    cc.on_ack(10000, 2, 2, [(10000, 10000, 10000, LINK)])
    assert cc.cwnd == 5249
    for i in range(1, 7):
        t = (i + 1) * 10000
        cc.on_ack(t, i + 2, i + 2, [(0, t, 10000 + 5000 * i, LINK)])
        if i <= 5:
            assert cc.cwnd == 5249 + 500 * i
    assert (cc.cwnd, cc.pacing_rate) == (10000, cc.max_rate)


def test_interim_acks_do_not_spend_additive_stages() -> None:
    cc = HPCC(10000, LINK, max_stage=1, ai_bytes=500)
    cc.on_ack(0, 1, 1, [(10000, 0, 0, LINK)])
    cc.on_ack(10000, 2, 5, [(10000, 10000, 10000, LINK)])
    for ack in (3, 4, 5, 6):
        t = (ack - 1) * 10000
        cc.on_ack(t, ack, 8, [(0, t, ack * 5000, LINK)])
        assert cc.cwnd == 5749
    # Only ACK 6 advanced the stage. At zero load the next scale hits the cap.
    cc.on_ack(60000, 7, 8, [(0, 60000, 30000, LINK)])
    assert cc.smoothed_u_q32 == 0
    assert cc.cwnd == 10000


@pytest.mark.parametrize("start", [0, 10**16])
def test_exact_target_resets_stage_independently_of_clock_origin(start: int) -> None:
    cc = HPCC(10000, LINK, ai_bytes=500, max_stage=1)
    samples = [(10000, 0), (10000, 10000), (0, 19500), (0, 24500)]
    for i, (queue, transmitted) in enumerate(samples):
        now = start + i * 10000
        cc.on_ack(now, i + 1, i + 1, [(queue, now, transmitted, LINK)])
    assert (cc.cwnd, cc.inc_stage) == (6249, 1)


def test_persistent_queue_never_raises_rate_and_floor_limits_cut() -> None:
    rates = []
    for queue in (0, 1000, 5000, 10000, 100000, 200000):
        cc = HPCC(10000, LINK, min_rate=2_000_000_001)
        cc.on_ack(0, 1, 1, [(queue, 0, 0, LINK)])
        cc.on_ack(10000, 2, 2, [(queue, 10000, 10000, LINK)])
        rates.append(cc.pacing_rate)
    assert rates == sorted(rates, reverse=True)
    assert rates[0] == LINK
    assert rates[-1] == 2_000_000_001


def test_byte_window_is_bounded_before_converting_to_rate() -> None:
    cc = HPCC(100, LINK, min_rate=1, ai_bytes=1)
    cc.on_ack(0, 1, 1, [(20000, 0, 0, LINK)])
    cc.on_ack(100, 2, 2, [(20000, 100, 100, LINK)])
    assert (cc.cwnd, cc.pacing_rate) == (1, 80_000_000)
    slow = HPCC(10000, 80e6)
    assert isinstance(slow.cwnd, int) and isinstance(slow.pacing_rate, int)
    assert slow.pacing_rate == slow.min_rate == 80_000_000


@pytest.mark.parametrize("stamp, tx", [(9, 200), (11, 99)])
def test_stale_hop_discards_whole_vector_and_keeps_history(stamp: int, tx: int) -> None:
    cc = HPCC(10000, LINK)
    cc.on_ack(10, 1, 1, [(10000, 10, 100, LINK)] * 2)
    cc.on_ack(8000, 2, 2, [(0, 8000, 5000, LINK), (0, stamp, tx, LINK)])
    assert cc.cwnd == 10000
    cc.on_ack(10010, 3, 3, [(10000, 10010, 10100, LINK), (0, 10010, 100, LINK)])
    assert cc.smoothed_u_q32 == 2 * ONE


def test_path_length_change_reseeds_without_committing_a_window() -> None:
    cc = HPCC(10000, LINK)
    cc.on_ack(0, 1, 2, [(0, 0, 0, LINK)])
    cc.on_ack(10000, 3, 4, [(10000, 10000, 10000, LINK)] * 2)
    assert (cc.cwnd, cc.last_update_seq) == (10000, 2)
    cc.on_ack(20000, 4, 7, [(10000, 20000, 20000, LINK)] * 2, nack=True)
    assert (cc.cwnd, cc.last_update_seq) == (5749, 4)  # after NACK rewind


def test_equal_timestamp_keeps_its_hop_and_new_link_seeds_independently() -> None:
    cc = HPCC(10000, LINK)
    cc.on_ack(0, 1, 1, [(10000, 0, 0, LINK, 1), (0, 0, 30000, LINK, 2)])
    cc.on_ack(100, 2, 2, [(0, 0, 10000, LINK, 1), (0, 100, 1, LINK, 3)])
    assert (cc.cwnd, cc.last_update_seq) == (10000, 1)
    cc.on_ack(10000, 3, 3, [(10000, 10000, 10000, LINK, 1), (0, 100, 1, LINK, 3)])
    assert cc.smoothed_u_q32 == 2 * ONE


def test_missing_hops_keep_baseline_and_duplicate_ack_can_supply_them() -> None:
    cc = HPCC(10000, LINK)
    cc.on_ack(0, 0, 2000, [(10000, 0, 0, LINK)])
    cc.on_ack(5000, 1000, 2000, [])
    assert (cc.cwnd, cc.last_update_seq) == (10000, 0)
    cc.on_ack(10000, 1000, 2000, [(10000, 10000, 10000, LINK)])
    assert cc.cwnd == cc.reference_window_bytes == 5749
    assert cc.last_update_seq == 2000


def test_finishing_ack_and_later_arrivals_leave_windows_unchanged() -> None:
    cc = HPCC(10000, LINK, total_bytes=2000)
    cc.on_ack(0, 1000, 2000, [(10000, 0, 0, LINK)])
    cc.on_ack(10000, 2000, 2000, [(10000, 10000, 10000, LINK)])
    cc.on_ack(20000, 1000, 2000, [(10000, 20000, 20000, LINK)])
    assert (cc.cwnd, cc.smoothed_u_q32) == (10000, ONE)


def test_days_trace_includes_zero_nack_old_acks_and_per_hop_floors() -> None:
    # Days fa99eb3, hpcc::on_ack. Hop two changes identity on the fourth ACK.
    cc = HPCC(10003, 8_200_000_007, min_rate=100_000_001, ai_bytes=249, max_stage=2)
    rows = [
        # ACK, next byte and the two hop samples.
        (0, 0, (100, 9, 40), (3081, 8, 1000)),
        (1200, 4000, (101, 3122, 3352), (3020, 3952, 4312)),
        (1100, 4000, (100, 3122, 6352), (3201, 7379, 8930)),
        (4000, 6000, (0, 8040, 7844), (161, 8811, 13)),
        (4100, 6000, (120, 10020, 11834), (701, 8874, 113)),
        (5100, 7100, (119, 12570, 14003), (1089, 12100, 1410)),
        (7200, 9000, (140, 22580, 24003), (710, 22120, 9100)),
    ]
    # Window, rate and smoothed Q32 utilization after each arrival.
    expected = [
        (10253, 8199940017, 4294967296),
        (9770, 7813655903, 4393773725),
        (8149, 6517244826, 5045869111),
        (9119, 7293012096, 4493775619),
        (7745, 6194141757, 5317452893),
        (6690, 5350394881, 4906233346),
        (7527, 6019794061, 4341771400),
    ]
    for (ack, nxt, a, b), state in zip(rows, expected, strict=True):
        second_id = 43 if ack < 4000 else 44
        hops = [(*a, 8_000_000_001, 21), (*b, 9_000_000_047, second_id)]
        cc.on_ack(max(a[1], b[1]), ack, nxt, hops, nack=ack == 0)
        assert (cc.cwnd, cc.pacing_rate, cc.smoothed_u_q32) == state


def test_days_scalar_hpcc_telemetry() -> None:
    path = Path(__file__).parents[1] / "reference/days/hpcc.json"
    fixture = json.loads(path.read_text())
    observed = fixture["observed"]
    packets = {p["payload"]: p for p in observed["packets"]}
    data = [p for p in packets.values() if p["kind"] == "hpcc_data"]
    # Only switch egresses stamp telemetry.
    rates = [fixture["links"][i]["rate_bps"] for i in data[0]["route"][1:]]
    cc = HPCC(5000, LINK, total_bytes=8000, ai_bytes=100, target_ppm=900000)
    for row in observed["feedback"]:
        now = row["time_ns"]
        nxt = max(
            p["psn"] + p["payload_bytes"] for p in data if p["sent_time_ns"] < now
        )
        hops = [
            (h["qlen_bytes"], h["ts_ns"], h["tx_bytes"], rate)
            for h, rate in zip(row["hops"], rates, strict=True)
        ]
        cc.on_ack(now, packets[row["payload"]]["acknowledgment"], nxt, hops)
        assert cc.snd_una == row["snd_una"]
        assert cc.cwnd == row["window_bytes"]
        assert cc.reference_window_bytes == row["reference_window_bytes"]
        assert cc.pacing_rate == row["current_rate_bps"]
        assert cc.smoothed_u_q32 == row["smoothed_u_q32"]
        assert cc.inc_stage == row["inc_stage"]
