"""HPCC Algorithm 1 with a 10 µs base RTT and a 10,000-byte host BDP."""

import pytest

from ns.flow.hpcc import HPCC


def test_first_ack_seeds_counters_and_default_increase_is_one_mtu() -> None:
    cc = HPCC(base_rtt=10e-6, max_rate=8e9, mtu=750)
    cc.on_ack(10e-6, ack=1, next_seq=3, hops=[(12000, 0, 100, 8e9)])
    assert (cc.utilization, cc.cwnd, cc.pacing_rate) == (1, 10000, 8e9)

    cc.on_ack(20e-6, 2, 4, [(10000, 10e-6, 10100, 8e9)])
    # One BDP transmitted and one persistently queued. W = 10000*.95/2 + 750.
    assert cc.utilization == pytest.approx(2)
    assert cc.cwnd == pytest.approx(5500)
    assert cc.pacing_rate == pytest.approx(4.4e9)


def test_aggregate_uses_busiest_links_own_time_and_minimum_queue() -> None:
    cc = HPCC(base_rtt=10e-6, max_rate=8e9, target=0.9, ai_bytes=500)
    cc.on_ack(10e-6, 1, 3, [(20000, 0, 0, 8e9), (5000, 0, 0, 4e9)])
    cc.on_ack(30e-6, 2, 4, [(1000, 10e-6, 8000, 8e9), (9000, 5e-6, 2500, 4e9)])
    # Hop 1 reports 0.1 + 0.8, hop 2 reports 1 + 1. The latter's 5 µs
    # interval gives it weight 1/2 even though the ACKs are 20 µs apart.
    assert cc.utilization == pytest.approx(1.5)
    assert cc.cwnd == pytest.approx(6500)
    assert cc.pacing_rate == pytest.approx(5.2e9)


def test_fast_updates_do_not_compound_a_cut_in_one_flight() -> None:
    cc = HPCC(base_rtt=10e-6, max_rate=8e9, target=0.9, ai_bytes=500)
    windows = []
    for i, ack in enumerate((1, 2, 4, 5, 6)):
        cc.on_ack((i + 1) * 20e-6, ack, ack + 3, [(10000, i * 20e-6, i * 20000, 8e9)])
        windows.append(cc.cwnd)
    # The same load persists. ACK 4 equals the first boundary, ACK 5 is
    # beyond it and commits 5000, so only ACK 6 computes from that value.
    assert windows == pytest.approx([10000, 5000, 5000, 5000, 2750])


def test_five_additive_steps_then_multiplicative_recovery_to_line_rate() -> None:
    cc = HPCC(base_rtt=10e-6, max_rate=8e9, target=0.9, ai_bytes=500)
    cc.on_ack(0, 1, 1, [(10000, 0, 0, 8e9)])
    cc.on_ack(10e-6, 2, 2, [(10000, 10e-6, 10000, 8e9)])
    assert cc.cwnd == pytest.approx(5000)

    # At half load AI earns 500 bytes per flight. The sixth update would
    # give 7500 * .9 / .5 + 500 = 14000 bytes, above the host BDP.
    for i in range(1, 7):
        t = (i + 1) * 10e-6
        cc.on_ack(t, i + 2, i + 2, [(0, t, 10000 + 5000 * i, 8e9)])
        if i <= 5:
            assert cc.cwnd == pytest.approx(5000 + 500 * i)
    assert cc.cwnd == pytest.approx(10000)
    assert cc.pacing_rate == cc.max_rate


def test_interim_acks_do_not_spend_additive_stages() -> None:
    cc = HPCC(base_rtt=10e-6, max_rate=8e9, max_stage=1, ai_bytes=500, target=0.9)
    cc.on_ack(0, 1, 1, [(10000, 0, 0, 8e9)])
    cc.on_ack(10e-6, 2, 5, [(10000, 10e-6, 10000, 8e9)])
    assert cc.cwnd == pytest.approx(5000)
    for ack in (3, 4, 5, 6):
        t = (ack - 1) * 10e-6
        cc.on_ack(t, ack, 8, [(0, t, ack * 5000, 8e9)])
        assert cc.cwnd == pytest.approx(5500)
    # Only ACK 6 advanced the stage. ACK 7 now scales from 5500.
    cc.on_ack(60e-6, 7, 8, [(0, 60e-6, 35000, 8e9)])
    assert cc.cwnd == pytest.approx(10000)


@pytest.mark.parametrize("start", [0.0, 1.0, 100.0])
def test_exact_target_resets_stage_independently_of_clock_origin(start: float) -> None:
    cc = HPCC(base_rtt=10e-6, max_rate=8e9, ai_bytes=500, max_stage=1)
    # A cut to 5250, exactly 95% utilization, then 50%. Equality at
    # the target resets the stage, leaving one additive step at half load.
    samples = [(10000, 0), (10000, 10000), (0, 19500), (0, 24500)]
    for i, (queue, transmitted) in enumerate(samples):
        now = start + i * 10e-6
        cc.on_ack(now, i + 1, i + 1, [(queue, now, transmitted, 8e9)])
    assert cc.cwnd == pytest.approx(6250)


def test_persistent_queue_never_raises_rate_and_floor_limits_cut() -> None:
    rates = []
    for queue in (0, 1000, 5000, 10000, 100000, 200000):
        cc = HPCC(base_rtt=10e-6, max_rate=8e9, min_rate=2e9)
        cc.on_ack(0, 1, 1, [(queue, 0, 0, 8e9)])
        cc.on_ack(10e-6, 2, 2, [(queue, 10e-6, 10000, 8e9)])
        rates.append(cc.pacing_rate)
    assert rates == sorted(rates, reverse=True)
    assert rates[0] == 8e9
    assert rates[-1] == 2e9


def test_stale_stamps_do_not_replace_baseline_and_idle_link_recovers() -> None:
    cc = HPCC(base_rtt=10e-6, max_rate=8e9, max_stage=0)
    cc.on_ack(0, 1, 1, [(10000, 0, 0, 8e9)])
    cc.on_ack(1e-6, 2, 2, [(0, 0, 10000, 8e9)])
    cc.on_ack(10e-6, 3, 3, [(10000, 10e-6, 10000, 8e9)])
    assert cc.cwnd == pytest.approx(5750)
    cc.on_ack(30e-6, 4, 4, [(0, 30e-6, 10000, 8e9)])
    assert cc.utilization == 0
    assert cc.pacing_rate == cc.max_rate


def test_invalid_link_or_changed_path_is_rejected() -> None:
    cc = HPCC(base_rtt=10e-6, max_rate=8e9)
    with pytest.raises(ValueError, match="link rate"):
        cc.on_ack(0, 1, 1, [(0, 0, 0, 0)])
    cc.on_ack(0, 1, 1, [(0, 0, 0, 8e9)])
    with pytest.raises(ValueError, match="path"):
        cc.on_ack(10e-6, 2, 2, [(0, 1e-6, 500, 8e9), (0, 2e-6, 500, 8e9)])
