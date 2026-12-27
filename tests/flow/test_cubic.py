"""Hand-calculated windows for the fixed-point Days CUBIC model."""

import pytest
import simpy

from ns.flow.cubic import TCPCubic
from ns.flow.flow import Flow
from ns.packet.packet import Packet
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.port.wire import Wire
from ns.utils.schedule import NS_PER_SECOND

S = TCPCubic.scale


def check_k(cubic: TCPCubic, gap: int) -> None:
    # With C = 2/5, K³ is the gap in segments times 5/2 seconds cubed.
    cube = gap * 5 * NS_PER_SECOND**3 // 2
    assert cubic.k_ns**3 <= cube < (cubic.k_ns + 1) ** 3


def test_public_times_remain_writable_in_seconds() -> None:
    cubic = TCPCubic()
    cubic.srtt = 0.012
    cubic.K = 2.3
    cubic.epoch_start = 0.0
    assert cubic.srtt_ns == 12_000_000
    assert cubic.k_ns == 2_300_000_000
    assert cubic.epoch_start_ns == 0
    cubic.epoch_start = None
    assert cubic.epoch_start_ns is None


def test_beta_is_the_retained_window_fraction() -> None:
    cubic = TCPCubic(mss=1000, cwnd=20000)
    assert cubic.beta == 0.7
    cubic.consecutive_dupacks_received()
    assert cubic.ssthresh == 14000
    assert cubic.cwnd == cubic.ssthresh + 3 * cubic.mss


@pytest.mark.parametrize("ack_bytes", [123, 1000, 2123])
def test_slow_start_adds_at_most_one_segment(ack_bytes: int) -> None:
    cubic = TCPCubic(mss=1000, cwnd=1000, ssthresh=100000)
    cubic.ack_received(rtt=0.1, acknowledged_bytes=ack_bytes)
    assert cubic.cwnd == 1000 + min(ack_bytes, 1000)


def test_slow_start_enters_avoidance_at_the_crossing_ack_time() -> None:
    cubic = TCPCubic(mss=1000, cwnd=1000, ssthresh=2500)
    cubic.ack_received(rtt=0.1, current_time=2)
    cubic.ack_received(rtt=0.1, current_time=3, acknowledged_bytes=2000)
    assert cubic.cwnd == 3000  # The Days CUBIC crossing is not clipped to ssthresh.
    assert cubic.epoch_start == 3
    assert cubic.W_max == 3
    assert cubic.K == 0


def test_epoch_at_time_zero_is_retained_on_the_next_ack() -> None:
    cubic = TCPCubic(mss=1000, cwnd=10000, ssthresh=2000)
    cubic.tcp_friendliness = False  # isolate the cubic curve from its friendly branch
    cubic.ack_received(rtt=0.1, current_time=0)
    # First no-loss epoch: Wmax=10, K=0, target=10+0.4*(0.1)^3.
    first = 10 * S + 40_000
    assert cubic.cwnd_scaled == first
    cubic.ack_received(rtt=0.1, current_time=1)
    assert cubic.epoch_start == 0
    assert cubic.cwnd_scaled == first + (532_400_000 - 40_000) * S // first


def test_cubic_step_occurs_once_per_advancing_ack_not_per_segment() -> None:
    short = TCPCubic(mss=1000, cwnd=10000, ssthresh=2000)
    cumulative = TCPCubic(mss=1000, cwnd=10000, ssthresh=2000)
    short.tcp_friendliness = cumulative.tcp_friendliness = False
    short.ack_received(rtt=0.1, acknowledged_bytes=123)
    cumulative.ack_received(rtt=0.1, acknowledged_bytes=3000)
    assert short.cwnd_scaled == cumulative.cwnd_scaled == 10 * S + 40_000
    # Even on the cubic branch, the estimate accrues credit per ACKed byte.
    assert short.w_est_scaled == 10 * S + 123 * S // 10_000
    assert cumulative.w_est_scaled == 10 * S + 3000 * S // 10_000


def test_smoothed_rtt_changes_the_lookahead_not_the_minimum_rtt() -> None:
    cubic = TCPCubic(mss=1000, cwnd=10000, ssthresh=2000)
    cubic.ack_received(rtt=0.1, current_time=0)
    cubic.ack_received(rtt=0.9, current_time=1)
    assert cubic.srtt == 0.2  # (7*0.1+0.9)/8 seconds.
    # The first friendly step reaches 10.1. At 1.2 s the target is 10.6912.
    first = 101 * S // 10
    assert cubic.cwnd_scaled == first + (691_200_000 - 100_000_000) * S // first


def test_missing_rtt_sample_preserves_srtt_but_true_zero_updates_it() -> None:
    cubic = TCPCubic(mss=1000)
    cubic.ack_received(rtt=0.2)
    cubic.ack_received(rtt=None)
    assert cubic.srtt == 0.2
    cubic.ack_received(rtt=0)
    assert cubic.srtt_ns == (7 * 200_000_000 + 1) // 8


def test_explicit_beta_keeps_its_documented_fraction_of_flight() -> None:
    cubic = TCPCubic(mss=1000, cwnd=20000, beta=0.5)
    cubic.set_before_control(1, 10000)
    cubic.consecutive_dupacks_received()
    assert cubic.ssthresh == 5000
    assert cubic.cwnd == cubic.ssthresh + 3 * cubic.mss
    cubic.dupack_over(1.1)
    check_k(cubic, 20 - 5)


def test_friendly_estimate_credits_acked_bytes_below_prior_window() -> None:
    cubic = TCPCubic(mss=1000, cwnd=10000, ssthresh=2000)
    cubic.set_before_control(2, 10000)
    cubic.consecutive_dupacks_received()
    cubic.dupack_over()
    cubic.ack_received(rtt=0.1, current_time=2.1)
    # With no time on the exit callback, this ACK starts the epoch.
    assert cubic.cwnd_scaled == 7 * S + 9 * S // (17 * 7)
    assert cubic.epoch_start == 2.1


def test_saturated_target_limits_a_cubic_ack_to_half_a_segment() -> None:
    cubic = TCPCubic(mss=1000, cwnd=100000, ssthresh=2000)
    cubic.ack_received(rtt=0, current_time=0)
    cubic.set_before_control(0, 100000)
    cubic.consecutive_dupacks_received()
    cubic.dupack_over(0)
    cubic.ack_received(rtt=0, current_time=200)
    # The cubic target is capped at 1.5 * cwnd before the ACK step.
    assert cubic.cwnd_scaled == 70 * S + S // 2


def test_later_loss_tracks_both_maxima_and_uses_actual_flight() -> None:
    cubic = TCPCubic(mss=1000, cwnd=30000, ssthresh=2000)
    cubic.set_before_control(1, 30000)
    cubic.consecutive_dupacks_received()
    cubic.dupack_over()
    cubic.cwnd = 20000
    cubic.set_before_control(4, 10000)
    cubic.consecutive_dupacks_received()
    assert cubic.W_last_max == 20
    assert cubic.W_max == 17  # 20*(1+0.7)/2, independently of reduced flight.
    assert cubic.K == 0
    assert cubic.epoch_start is None
    assert cubic.ssthresh == 7000
    cubic.dupack_over(4.1)
    assert cubic.epoch_start == 4.1
    assert cubic.cwnd == cubic.ssthresh
    check_k(cubic, 17 - 7)


def test_disabling_fast_convergence_preserves_the_observed_maximum() -> None:
    cubic = TCPCubic(mss=1000, cwnd=20000, ssthresh=2000)
    cubic.W_max = 30
    cubic.fast_convergence = False
    cubic.consecutive_dupacks_received()
    assert cubic.W_max == cubic.W_last_max == 20


def test_cubic_step_never_reduces_a_window_above_the_target() -> None:
    cubic = TCPCubic(mss=1000, cwnd=20000, ssthresh=2000)
    cubic.ack_received(rtt=0.1, current_time=0)
    # The friendly estimate grew by 1/20 segment. At 0.1 and 0.2 seconds
    # the cubic target is still lower, so both ACK steps are zero.
    cubic.tcp_friendliness = False
    for now in (0, 0.1):
        cubic.ack_received(rtt=0.1, current_time=now)
        assert cubic.cwnd_scaled == 20 * S + S // 20
        assert cubic.cwnd > cubic.ssthresh


def test_partial_recovery_ack_deflates_and_extra_dupacks_inflate() -> None:
    cubic = TCPCubic(mss=1000, cwnd=20000)
    cubic.set_before_control(2, 10000)
    cubic.consecutive_dupacks_received()
    cubic.more_dupacks_received()
    assert cubic.cwnd == 7000 + 4 * cubic.mss
    cubic.partial_ack_received(123, 2.1)
    assert cubic.cwnd == 11000 - 123
    cubic.dupack_over(2.2)
    assert cubic.cwnd == 7000
    assert cubic.epoch_start == 2.2


def test_tiny_flight_inflates_from_the_two_segment_threshold_floor() -> None:
    cubic = TCPCubic(mss=1000, cwnd=20000)
    cubic.set_before_control(1, 123)
    cubic.consecutive_dupacks_received()
    assert cubic.cwnd == cubic.ssthresh + 3 * cubic.mss
    assert cubic.ssthresh == 2000
    cubic.dupack_over()
    assert cubic.cwnd == 2000


def test_timeout_forgets_peak_but_preserves_prior_window_and_srtt() -> None:
    cubic = TCPCubic(mss=1000, cwnd=20000, ssthresh=2000)
    cubic.ack_received(rtt=0.1)
    cubic.set_before_control(2, 10000)
    prior = cubic.cwnd_scaled
    cubic.timer_expired()
    assert cubic.cwnd == 1000
    assert cubic.ssthresh == 7000
    assert cubic.W_max == 0
    assert cubic.w_last_max_scaled == prior
    assert cubic.epoch_start is None
    assert cubic.K == 0
    assert cubic.srtt == 0.1


def test_finite_flow_with_data_loss_delivers_short_final_segment_once() -> None:
    env = simpy.Environment()
    flow = Flow(fid=8, src="src", dst="dst", size=8123, finish_time=5)
    cubic = TCPCubic(mss=1000, cwnd=4000, ssthresh=4000)
    sender = TCPPacketGenerator(env, flow, cubic)
    receiver = TCPSink(env)
    down = Wire(env, lambda: 0.01)
    up = Wire(env, lambda: 0.01)
    attempts = []

    class DropFirstSegment:
        def put(self, packet: Packet) -> None:
            attempts.append((packet.packet_id, packet.size))
            if len(attempts) == 1:
                return
            down.put(packet)

    sender.out = DropFirstSegment()
    down.out = receiver
    receiver.out = up
    up.out = sender
    env.run(until=5)
    assert sender.last_ack == receiver.bytes_delivered == 8123
    assert attempts.count((0, 1000)) == 2
    assert any(size == 123 for _, size in attempts)
    assert not sender.segment_state
    env.run(until=10)
    assert sender.last_ack == receiver.bytes_delivered == 8123
