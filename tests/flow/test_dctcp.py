"""DCTCP observation windows and Reno responses, in bytes."""

import json
from pathlib import Path

from ns.flow.dctcp import DCTCP


def test_first_ack_closes_at_zero_then_ece_suppresses_slow_start() -> None:
    cc = DCTCP(mss=1000)
    assert (cc.cwnd, cc.ssthresh, cc.alpha) == (2000, 65535, 1)

    cc.on_ack(now_ns=10000, ack=500, next_seq=2000, ece=False)
    assert (cc.cwnd, cc.alpha) == (2500, 15 / 16)
    cc.on_ack(20000, ack=2000, next_seq=3000, ece=True)
    # Equality leaves the observation open, even on a cumulative ACK.
    assert (cc.cwnd, cc.alpha) == (2500, 15 / 16)
    cc.on_ack(30000, ack=3000, next_seq=4000, ece=True)
    assert cc.alpha == 241 / 256
    assert cc.cwnd == cc.ssthresh == 1323


def test_mixed_window_counts_new_bytes_including_the_closing_ack() -> None:
    cc = DCTCP(mss=1000, cwnd=8000, ssthresh=8000)
    cc.on_ack(10000, 1000, 4000, ece=False)
    cc.on_ack(20000, 1500, 5000, ece=True)
    cc.on_ack(30000, 1500, 5000, ece=True)  # duplicate
    cc.on_ack(40000, 1000, 5000, ece=True)  # stale
    cc.on_ack(50000, 3500, 6000, ece=False)
    cc.on_ack(60000, 4000, 8000, ece=True)
    assert (cc.alpha, cc.cwnd) == (15 / 16, 8000)

    cc.on_ack(70000, 5000, 9000, ece=False)
    # Two marked 500-byte advances among 4000 new bytes. The unmarked
    # closing ACK spends no Reno credit and the cut clears earlier credit.
    assert cc.alpha == (15 / 16) ** 2 + (1 / 4) / 16
    assert cc.cwnd == cc.ssthresh == 4421
    cc.on_ack(80000, 9000, 9400, ece=False)
    assert cc.cwnd == 4421
    cc.on_ack(90000, 9422, 10000, ece=False)
    assert cc.cwnd == 5421
    assert cc.alpha == (229 / 256) * (15 / 16)


def test_loss_keeps_the_observation_and_prevents_a_second_cut() -> None:
    cc = DCTCP(mss=1000, cwnd=8000, ssthresh=8000)
    cc.on_ack(10000, 1000, 4000, ece=False)
    cc.on_ack(20000, 2000, 8000, ece=True)
    for i in range(3):
        assert cc.on_ack(30000, 2000, 8000, ece=True) == (i == 2)
    assert (cc.cwnd, cc.ssthresh) == (6000, 3000)
    assert cc.on_ack(40000, 5000, 8000, ece=False)  # next gap
    assert cc.alpha == 229 / 256
    assert cc.cwnd == 4000  # deflate by 3000 and restore one MSS
    assert not cc.on_ack(50000, 8000, 9000, ece=True)
    assert cc.cwnd == 3000
    # Equality exits fast recovery. The next ACK still uses Reno, then
    # releases the guard. Both marked ACKs counted in the estimate.
    for _ in range(3):
        assert not cc.on_ack(60000, 8000, 9000, ece=True)
    assert not cc.on_ack(70000, 9000, 9000, ece=True)
    assert cc.alpha == (229 / 256) * (15 / 16) + 1 / 16
    assert cc.cwnd == 3000
    cc.on_ack(80000, 10000, 10000, ece=True)
    assert cc.cwnd == 3000 * (131072 - cc.alpha_q16) // 131072


def test_partial_ack_deflation_and_duplicate_inflation() -> None:
    cc = DCTCP(mss=1000)
    for _ in range(3):
        assert not cc.on_ack(0, 0, 0, ece=True)  # no flight
    for _ in range(3):
        cc.on_ack(10000, 0, 20000, ece=True)
    # Only the two-segment window counts, so the minimum threshold applies.
    assert (cc.cwnd, cc.ssthresh, cc.alpha) == (5000, 2000, 1)
    assert cc.on_ack(20000, 500, 20000, ece=False)
    assert (cc.cwnd, cc.alpha) == (4500, 15 / 16)
    assert not cc.on_ack(30000, 500, 20000, ece=True)
    assert cc.cwnd == 5500
    assert cc.on_ack(40000, 19000, 20000, ece=True)
    assert cc.cwnd == 1000  # even a large partial ACK leaves one MSS
    cc.on_ack(50000, 21000, 22000, ece=True)
    assert cc.cwnd == 2000


def test_timeout_preserves_marks_and_guarded_acks_grow_even_with_ece() -> None:
    cc = DCTCP(mss=1000)
    cc.on_ack(0, 1000, 2000, ece=False)
    cc.on_ack(10000, 2000, 10000, ece=True)
    cc.on_timeout(now_ns=20000, next_seq=10000)
    assert (cc.cwnd, cc.ssthresh) == (1000, 2000)
    assert cc.on_ack(30000, 3000, 10000, ece=True)
    assert (cc.cwnd, cc.alpha) == (2000, 241 / 256)
    assert not cc.on_ack(40000, 11000, 12000, ece=True)
    assert cc.cwnd == 4000
    cc.on_ack(50000, 13000, 14000, ece=True)
    assert cc.cwnd == 4000 * (131072 - cc.alpha_q16) // 131072


def test_more_marked_bytes_never_give_a_larger_window() -> None:
    windows = []
    for marked in (0, 1000, 2000, 3000, 4000):
        cc = DCTCP(mss=1000, cwnd=8000, ssthresh=8000)
        cc.on_ack(0, 1000, 4000, ece=False)
        for ack in range(2000, 5001, 1000):
            cc.on_ack(10000, ack, 8000, ece=ack - 1000 <= marked)
        windows.append(cc.cwnd)
    assert windows == sorted(windows, reverse=True)
    assert windows[0] > windows[-1]


def test_unmarked_reno_avoidance_recovers_the_previous_peak() -> None:
    cc = DCTCP(mss=1000, cwnd=8000)
    cc.on_ack(0, 1000, 8000, ece=True)
    assert cc.cwnd == 4000
    ack = 1000
    for i in range(4, 8):
        ack += i * 1000
        cc.on_ack(i * 10_000, ack, ack, ece=False)
        assert cc.cwnd == (i + 1) * 1000


def test_ack_is_capped_at_sent_bytes_and_cuts_stop_at_one_mss() -> None:
    cc = DCTCP(mss=100)
    cc.on_ack(0, 999, 100, ece=True)
    assert (cc.cwnd, cc.window_end) == (100, 100)
    cc.on_ack(1, 200, 200, ece=True)
    assert (cc.cwnd, cc.window_end) == (100, 200)


def test_rounding_of_marked_bytes_loss_and_credit() -> None:
    # Replay the inputs of Days fa99eb3 with the new loss rule. On the third duplicate
    # 5005 bytes are outstanding, but the mark left a window of just 1816.
    cc = DCTCP(mss=1001)
    events = [
        # SND.NXT, ACK, ECE, alpha * 65536, cwnd, ssthresh, CA credit
        (3003, 331, False, 61440, 2333, 65535, 0),
        (4004, 1666, True, 61440, 2333, 65535, 0),
        (5005, 3003, False, 61440, 3334, 65535, 0),
        (6006, 3004, True, 59647, 1816, 1816, 0),
        (8008, 3004, True, 59647, 1816, 1816, 0),
        (8008, 3004, True, 59647, 1816, 1816, 0),
        (8009, 3004, True, 59647, 5005, 2002, 0),
        (9009, 3505, False, 59647, 4504, 2002, 0),
        (9009, 8009, True, 59605, 2002, 2002, 0),
        (10010, 8010, False, 59605, 2002, 2002, 1),
        (11011, 9100, True, 59972, 1085, 1085, 0),
        (11011, 10200, False, 59972, 2086, 1085, 15),
    ]
    for now, (nxt, ack, ece, alpha, cwnd, threshold, credit) in enumerate(events, 17):
        cc.on_ack(now, ack, nxt, ece)
        assert (cc.alpha_q16, cc.cwnd, cc.ssthresh, cc.ca_credit) == (
            alpha,
            cwnd,
            threshold,
            credit,
        )
        assert isinstance(cc.cwnd, int)


def test_days_flushes_the_last_quantum_of_alpha() -> None:
    cc = DCTCP()
    for ack in range(1, 140):
        cc.on_ack(ack, ack, ack, False)
    assert cc.alpha_q16 == 15
    cc.on_ack(140, 140, 140, False)
    assert cc.alpha_q16 == cc.alpha == 0


def test_days_scalar_dctcp_acks() -> None:
    path = Path(__file__).parents[1] / "reference/days/dctcp.json"
    observed = json.loads(path.read_text())["observed"]
    acks = [p for p in observed["packets"] if p["kind"] == "tcp_ack"]
    cc = DCTCP(mss=1000)
    for packet, row in zip(acks, observed["tcp"], strict=True):
        ack = packet["acknowledgment"]
        nxt = ack - row["acked_bytes"] + row["flight_bytes"]
        assert cc.cwnd == row["before_cwnd_bytes"]
        now = packet["arrivals_ns"][-1]
        assert not cc.on_ack(now, ack, nxt, bool(packet["ecn_marked"]))
        assert cc.cwnd == row["after_cwnd_bytes"]
        assert cc.ssthresh == row["after_ssthresh_bytes"]
        assert cc.ca_credit == row["after_ca_credit"]
        assert cc.alpha_q16 == row["after_alpha"]
        assert cc.window_end == row["after_window_end"]
        assert cc.bytes_acked == row["after_bytes_acked"]
        assert cc.bytes_marked == row["after_bytes_marked"]
        assert cc.duplicate_acks == row["after_dupacks"]
        assert cc.recovery_high_sequence == row["after_recovery_high"]
        phase = "slow_start" if cc.cwnd < cc.ssthresh else "congestion_avoidance"
        assert phase == row["after_phase"]
