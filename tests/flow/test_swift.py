"""Swift Algorithm 1 windows in packets and inter-packet gaps in seconds."""

import pytest

from ns.flow.swift import Swift


def test_delay_below_at_and_above_target() -> None:
    cc = Swift(initial_cwnd=4)
    cc.on_ack(10e-6, delay=10e-6, num_acked=4)
    assert cc.cwnd == 5  # four packets at 1/4 packet each
    cc.on_ack(50e-6, delay=25e-6)
    assert cc.cwnd == 5
    cc.on_ack(100e-6, delay=50e-6)
    # Twice the target gives a cut of 0.8 * (50 - 25) / 50 = 0.4.
    assert cc.cwnd == pytest.approx(3)
    assert cc.gap == 0


def test_fractional_window_paces_one_packet_and_uses_full_additive_step() -> None:
    cc = Swift()
    cc.on_ack(100e-6, delay=100e-6)
    assert cc.cwnd == 0.5  # max_cut limits the calculated 60% decrease
    assert cc.gap == pytest.approx(200e-6)
    cc.on_ack(300e-6, delay=10e-6)
    assert cc.cwnd == 1.5
    assert cc.gap == 0


def test_rtt_guard_is_shared_by_delay_and_fast_recovery() -> None:
    cc = Swift(initial_cwnd=8)
    cc.on_ack(1, delay=100e-6, rtt=0.125)
    assert cc.cwnd == 4
    cc.on_loss(1.0625)
    assert cc.cwnd == 4
    # Line 27 also records unchanged windows. Only half an RTT has
    # elapsed since the previous non-increase, so this loss cannot cut.
    cc.on_loss(1.125)
    assert cc.cwnd == 4
    cc.on_loss(1.25)
    assert cc.cwnd == 2


def test_sum_of_base_and_hop_delay_counts_as_exact_target() -> None:
    cc = Swift(initial_cwnd=4, hops=1)
    cc.on_ack(26e-6, delay=26e-6)
    assert cc.cwnd == 4


def test_cut_allowed_at_exact_rtt_despite_float_rounding() -> None:
    cc = Swift(initial_cwnd=4)
    cc.on_loss(1e-6, rtt=25e-6)
    cc.on_loss(26e-6)
    assert cc.cwnd == 1


def test_fifth_consecutive_timeout_resets_even_within_guard() -> None:
    cc = Swift(initial_cwnd=16)
    for i in range(4):
        cc.on_loss(i * 0.001, timeout=True, rtt=20e-6)
        assert cc.cwnd == 8 / 2**i
    cc.on_loss(0.003001, timeout=True)
    assert cc.cwnd == 0.001
    assert cc.gap == pytest.approx(0.020)


@pytest.mark.parametrize("fast_recovery", [False, True])
def test_ack_or_fast_recovery_breaks_a_streak_of_timeouts(fast_recovery: bool) -> None:
    cc = Swift(initial_cwnd=16)
    for i in range(4):
        cc.on_loss(i * 0.001, timeout=True)
    if fast_recovery:
        cc.on_loss(0.004)
    else:
        cc.on_ack(0.004, delay=10e-6)
    cc.on_loss(0.005, timeout=True)
    assert cc.cwnd == (0.25 if fast_recovery else 1)


@pytest.mark.parametrize("window, target_us", [(0.25, 40), (1, 32), (4, 28)])
def test_hop_and_inverse_square_root_flow_scaling(
    window: float, target_us: int,
) -> None:
    cc = Swift(
        hops=3, flow_scale=12e-6, min_cwnd=0.25, max_cwnd=4, initial_cwnd=window,
    )
    # Three hops add 3 µs. At one packet the flow term adds
    # 12 * (1 - 1/2) / (2 - 1/2) = 4 µs.
    assert cc.target_delay == pytest.approx(target_us * 1e-6)


def test_endpoint_uses_smoothed_delay_and_smaller_window_wins() -> None:
    cc = Swift(initial_cwnd=4, endpoint_target=10e-6)
    cc.on_ack(30e-6, delay=10e-6, endpoint_delay=20e-6)
    assert cc.fabric_window == 4.25
    assert cc.cwnd == pytest.approx(2.4)
    cc.on_ack(80e-6, delay=10e-6, endpoint_delay=0)
    # The endpoint still sees 3/4 * 20 + 1/4 * 0 = 15 µs.
    assert cc.cwnd == pytest.approx(2.4 * (1 - 0.8 / 3))
    cc.on_loss(150e-6)
    cc.on_loss(250e-6)
    assert cc.cwnd == cc.fabric_window
    assert cc.cwnd < cc.endpoint_window


def test_increasing_delay_never_increases_the_resulting_window() -> None:
    windows = []
    for delay in (10e-6, 25e-6, 30e-6, 50e-6, 100e-6, 1e-3):
        cc = Swift(initial_cwnd=4)
        cc.on_ack(0.01, delay=delay)
        windows.append(cc.cwnd)
    assert windows == sorted(windows, reverse=True)
    assert windows[0] > windows[-1] == 2


def test_clear_path_recovers_to_the_maximum() -> None:
    cc = Swift(initial_cwnd=4, max_cwnd=4)
    cc.on_loss(0, rtt=20e-6)
    assert cc.cwnd == 2
    for i in range(1, 11):
        cc.on_ack(i * 20e-6, delay=20e-6)
    assert (cc.cwnd, cc.gap) == (4, 0)


def test_invalid_window_bounds_and_delay_are_rejected() -> None:
    with pytest.raises(ValueError, match="cwnd"):
        Swift(min_cwnd=0)
    cc = Swift()
    with pytest.raises(ValueError, match="delay"):
        cc.on_ack(0, delay=-1)
