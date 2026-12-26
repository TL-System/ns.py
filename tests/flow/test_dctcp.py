"""DCTCP observation windows and Reno responses, in bytes."""

from ns.flow.dctcp import DCTCP


def test_first_ack_closes_at_zero_then_ece_suppresses_slow_start() -> None:
    cc = DCTCP(mss=1000)
    assert (cc.cwnd, cc.ssthresh, cc.alpha) == (2000, 65535, 1)

    cc.on_ack(0.01, ack=500, next_seq=2000, ece=False)
    assert (cc.cwnd, cc.alpha) == (2500, 15 / 16)
    cc.on_ack(0.02, ack=2000, next_seq=3000, ece=True)
    # Equality leaves the observation open, even on a cumulative ACK.
    assert (cc.cwnd, cc.alpha) == (2500, 15 / 16)
    cc.on_ack(0.03, ack=3000, next_seq=4000, ece=True)
    assert cc.alpha == 241 / 256
    assert cc.cwnd == cc.ssthresh == 2500 * (1 - cc.alpha / 2)


def test_mixed_window_counts_new_bytes_including_the_closing_ack() -> None:
    cc = DCTCP(mss=1000, cwnd=8000, ssthresh=8000)
    cc.on_ack(0.01, 1000, 4000, ece=False)
    cc.on_ack(0.02, 1500, 5000, ece=True)
    cc.on_ack(0.03, 1500, 5000, ece=True)  # duplicate
    cc.on_ack(0.04, 1000, 5000, ece=True)  # stale
    cc.on_ack(0.05, 3500, 6000, ece=False)
    cc.on_ack(0.06, 4000, 8000, ece=True)
    assert (cc.alpha, cc.cwnd) == (15 / 16, 8000)

    cc.on_ack(0.07, 5000, 9000, ece=False)
    # Two marked 500-byte advances among 4000 new bytes. The unmarked
    # closing ACK spends no Reno credit and the cut clears earlier credit.
    assert cc.alpha == (15 / 16) ** 2 + (1 / 4) / 16
    assert cc.cwnd == cc.ssthresh == 4421.875
    cc.on_ack(0.08, 9000, 9400, ece=False)
    assert cc.cwnd == 4421.875
    cc.on_ack(0.09, 9422, 10000, ece=False)
    assert cc.cwnd == 5421.875
    assert cc.alpha == (229 / 256) * (15 / 16)


def test_loss_keeps_the_observation_and_prevents_a_second_cut() -> None:
    cc = DCTCP(mss=1000, cwnd=8000, ssthresh=8000)
    cc.on_ack(0.01, 1000, 4000, ece=False)
    cc.on_ack(0.02, 2000, 8000, ece=True)
    for i in range(3):
        assert cc.on_ack(0.03, 2000, 8000, ece=True) == (i == 2)
    assert (cc.cwnd, cc.ssthresh) == (6000, 3000)
    assert cc.on_ack(0.04, 5000, 8000, ece=False)  # next gap
    assert cc.alpha == 229 / 256
    assert cc.cwnd == 4000  # deflate by 3000 and restore one MSS
    assert not cc.on_ack(0.05, 8000, 9000, ece=True)
    assert cc.cwnd == 3000
    # Equality exits fast recovery. The next ACK still uses Reno, then
    # releases the guard. Both marked ACKs counted in the estimate.
    for _ in range(3):
        assert not cc.on_ack(0.06, 8000, 9000, ece=True)
    assert not cc.on_ack(0.07, 9000, 9000, ece=True)
    assert cc.alpha == (229 / 256) * (15 / 16) + 1 / 16
    assert cc.cwnd == 3000
    cc.on_ack(0.08, 10000, 10000, ece=True)
    assert cc.cwnd == 3000 * (1 - cc.alpha / 2)


def test_partial_ack_deflation_and_duplicate_inflation() -> None:
    cc = DCTCP(mss=1000)
    for _ in range(3):
        assert not cc.on_ack(0, 0, 0, ece=True)  # no flight
    for _ in range(3):
        cc.on_ack(0.01, 0, 20000, ece=True)
    assert (cc.cwnd, cc.ssthresh, cc.alpha) == (13000, 10000, 1)
    assert cc.on_ack(0.02, 500, 20000, ece=False)
    assert (cc.cwnd, cc.alpha) == (12500, 15 / 16)
    assert not cc.on_ack(0.03, 500, 20000, ece=True)
    assert cc.cwnd == 13500
    assert cc.on_ack(0.04, 19000, 20000, ece=True)
    assert cc.cwnd == 1000  # even a large partial ACK leaves one MSS
    cc.on_ack(0.05, 21000, 22000, ece=True)
    assert cc.cwnd == 10000


def test_timeout_preserves_marks_and_guarded_acks_grow_even_with_ece() -> None:
    cc = DCTCP(mss=1000)
    cc.on_ack(0, 1000, 2000, ece=False)
    cc.on_ack(0.01, 2000, 10000, ece=True)
    cc.on_timeout(0.02, next_seq=10000)
    assert (cc.cwnd, cc.ssthresh) == (1000, 4000)
    assert cc.on_ack(0.03, 3000, 10000, ece=True)
    assert (cc.cwnd, cc.alpha) == (2000, 241 / 256)
    assert not cc.on_ack(0.04, 11000, 12000, ece=True)
    assert cc.cwnd == 3000
    cc.on_ack(0.05, 13000, 14000, ece=True)
    assert cc.cwnd == 3000 * (1 - cc.alpha / 2)


def test_more_marked_bytes_never_give_a_larger_window() -> None:
    windows = []
    for marked in (0, 1000, 2000, 3000, 4000):
        cc = DCTCP(mss=1000, cwnd=8000, ssthresh=8000)
        cc.on_ack(0, 1000, 4000, ece=False)
        for ack in range(2000, 5001, 1000):
            cc.on_ack(0.01, ack, 8000, ece=ack - 1000 <= marked)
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
        cc.on_ack(i * 0.01, ack, ack, ece=False)
        assert cc.cwnd == (i + 1) * 1000


def test_ack_is_capped_at_sent_bytes_and_cuts_stop_at_one_mss() -> None:
    cc = DCTCP(mss=100)
    cc.on_ack(0, 999, 100, ece=True)
    assert (cc.cwnd, cc.window_end) == (100, 100)
    cc.on_ack(1, 200, 200, ece=True)
    assert (cc.cwnd, cc.window_end) == (100, 200)
