"""How much of the flight counts at fast retransmit and timeout.

The cases were computed by hand from RFC 5681 (sections 3.1 and 4.3) and RFC 9438 (section 4.1.2). A
segment has 1,000 bytes. Each case gives the bytes in flight, the threshold of Reno and DCTCP in
bytes, and the threshold and the prior window of CUBIC in segments.
"""

from dataclasses import astuple, dataclass

import pytest
import simpy

from ns.flow.cc import CongestionControl, TCPReno
from ns.flow.cubic import TCPCubic
from ns.flow.dctcp import DCTCP
from ns.flow.flow import Flow
from ns.packet.packet import Packet
from ns.packet.tcp_generator import TCPPacketGenerator

SEG = TCPCubic.scale


@dataclass
class State:
    """The controllers before a timeout, with the data up to `recover` sent before the last loss."""

    reno: TCPReno
    cubic: TCPCubic
    dctcp: DCTCP
    recover: int


def state(window: float, threshold: float, recover: int, *, cubic: tuple[float, float]) -> State:
    reno = TCPReno(mss=1000, cwnd=int(window), ssthresh=int(threshold))
    curve = TCPCubic(mss=1000)
    curve.cwnd_scaled, curve.ssthresh_scaled = (int(w * SEG) for w in cubic)
    curve.srtt_ns = 1
    dctcp = DCTCP(mss=1000, cwnd=int(window), ssthresh=int(threshold))
    dctcp.alpha_q16, dctcp.window_end = 32_768, 20_000
    dctcp.recovery_high_sequence = recover
    return State(reno, curve, dctcp, recover)


def recovery(duplicates: int) -> State:
    """A fast recovery of 20 segments, after some duplicate ACKs. Each adds a segment."""
    s = state(10_000 + 1_000 * duplicates, 10_000, 20_000, cubic=(14 + duplicates, 14))
    s.cubic.w_max_scaled = s.cubic.w_last_max_scaled = 20 * SEG
    s.cubic.in_fast_recovery = s.dctcp.in_fast_recovery = True
    s.dctcp.duplicate_acks = duplicates
    return s


def expire(s: State, flight: int, high: int) -> None:
    """The timer expires with `flight` bytes outstanding, and byte `high` as the next to send."""
    repairing = s.dctcp.in_fast_recovery or high - flight < s.recover
    for cc in (s.reno, s.cubic):
        cc.set_before_control(1, flight)
        if repairing:
            cc.retransmission_lost(s.dctcp.in_fast_recovery)
        cc.timer_expired()
    s.dctcp._last_ack = high - flight
    s.dctcp.on_timeout(1, high)
    s.recover = high


def check(s: State, flight: int, high: int, bytes_: int, scaled: int, prior: float) -> None:
    """Let the timer expire and compare everything that a timeout changes."""
    observation = s.dctcp.alpha_q16, s.dctcp.window_end, s.dctcp.bytes_acked, s.dctcp.bytes_marked
    srtt = s.cubic.srtt_ns
    expire(s, flight, high)
    for cc in (s.reno, s.dctcp):
        assert (cc.cwnd, cc.ssthresh, cc.ca_credit) == (1_000, bytes_, 0)

    cubic = s.cubic
    assert (cubic.cwnd_scaled, cubic.ssthresh_scaled) == (SEG, scaled)
    assert cubic.w_last_max_scaled == prior * SEG
    assert (cubic.w_max_scaled, cubic.w_est_scaled, cubic.k_ns) == (0, 0, 0)
    assert cubic.epoch_start_ns is None
    assert cubic.srtt_ns == srtt
    assert not cubic.in_fast_recovery

    dctcp = s.dctcp
    assert not dctcp.in_fast_recovery
    assert (dctcp.duplicate_acks, dctcp.recovery_high_sequence) == (0, high)
    after = dctcp.alpha_q16, dctcp.window_end, dctcp.bytes_acked, dctcp.bytes_marked
    assert after == observation


@pytest.mark.parametrize(
    ("flight", "half", "scaled"), [(7_000, 3_500, 4_900_000_000), (10_000, 5_000, 7 * SEG)]
)
def test_flight_within_the_window_counts_in_full(flight: int, half: int, scaled: int) -> None:
    s = state(10_000, 65_535, 0, cubic=(10, 65.535))
    for cc in (s.reno, s.cubic, s.dctcp):
        cc.set_before_control(1, flight)
        cc.consecutive_dupacks_received()
    assert s.reno.ssthresh == s.dctcp.ssthresh == half
    assert s.cubic.ssthresh_scaled == scaled
    check(state(10_000, 65_535, 0, cubic=(10, 65.535)), flight, flight, half, scaled, 10)


@pytest.mark.parametrize("timeout", [False, True])
def test_cubic_counts_whole_bytes_but_remembers_the_fraction(timeout: bool) -> None:
    cubic = TCPCubic(mss=1000, cwnd=27_000)
    s = Sender(cubic, size=27_000)
    s.ack(20_000)
    cubic.cwnd_scaled = cubic.ssthresh_scaled = 6_999_300_000
    assert s.sender.bytes_in_flight == 7_000
    if timeout:
        s.expire()
    else:
        s.ack(20_000, 3)
    assert s.sender.recovery_high_sequence == 27_000
    assert (cubic.ssthresh_scaled, cubic.w_last_max_scaled) == (4_899_300_000, 6_999_300_000)


@pytest.mark.parametrize("timeout", [False, True])
def test_dctcp_loss_after_a_mark_counts_the_reduced_window(timeout: bool) -> None:
    cc = DCTCP(mss=1000, cwnd=20_000)
    cc.on_ack(1, 1_000, 20_000, True)
    assert (cc.alpha_q16, cc.cwnd, cc.ssthresh) == (65_536, 10_000, 10_000)
    if timeout:
        cc.on_timeout(2, 20_000)
    else:
        assert [cc.on_ack(2, 1_000, 20_000, False) for _ in range(3)] == [False, False, True]
    assert (cc.ssthresh, cc.cwnd) == (5_000, 1_000 if timeout else 8_000)


def test_cubic_floor_can_put_the_epoch_above_the_peak() -> None:
    cubic = TCPCubic(mss=1000, cwnd=2_000, ssthresh=2_000)
    cubic.W_max = 3
    cubic.set_before_control(0, 4_000)
    cubic.consecutive_dupacks_received()
    cubic.ack_received_bytes(4_000, 1e-9, 1e-9)
    cubic.dupack_over(1e-9)
    assert (cubic.cwnd_scaled, cubic.w_max_scaled, cubic.k_ns) == (2 * SEG, 1_700_000_000, 0)


# 1. The retransmission of a fast recovery is lost


@pytest.mark.parametrize(("duplicates", "flight"), [(3, 20_000), (50, 60_000)])
def test_the_retransmission_is_lost(duplicates: int, flight: int) -> None:
    """New data that was sent for the duplicates does not count: 10,000 / 2 and 14 x 0.7."""
    check(recovery(duplicates), flight, flight, 5_000, 9_800_000_000, 14)


def test_after_a_partial_ack() -> None:
    """15,000 of 20,000 bytes have arrived. The 5,000 in flight are less than the window was."""
    s = recovery(3)
    s.reno.partial_ack_received(15_000, 1)
    s.cubic.partial_ack_received(15_000, 1)
    s.dctcp._last_ack = 0
    s.dctcp.on_ack(1, 15_000, 20_000, True)
    assert (s.reno.cwnd, s.cubic.cwnd_scaled) == (1_000, 3 * SEG)
    check(s, 5_000, 20_000, 2_500, 3_500_000_000, 14)


def test_cubic_limits_the_flight_in_whole_bytes() -> None:
    """A threshold of 6.9993 segments gives 6,999 bytes, and the second cut 4.8993 segments."""
    cubic = TCPCubic(mss=1000, cwnd=10_000)
    cubic.set_before_control(1, 9_999)
    cubic.consecutive_dupacks_received()
    assert cubic.ssthresh_scaled == 6_999_300_000
    cubic.set_before_control(1, 9_999)
    cubic.retransmission_lost(True)
    cubic.timer_expired()
    assert cubic.ssthresh_scaled == 4_899_300_000


# 2. Another segment below the recovery point of a timeout is lost


def test_after_an_ack_that_follows_the_timeout() -> None:
    """The window is two segments now, so both cuts reach their floor."""
    s = recovery(50)
    expire(s, 60_000, 60_000)
    s.reno.ack_received_bytes(1_000, 1, 1)
    s.cubic.ack_received_bytes(1_000, 1, 1)
    s.dctcp.on_ack(1, 1_000, 60_000, True)
    check(s, 59_000, 60_000, 2_000, 2 * SEG, 2)


def test_the_window_limits_the_flight() -> None:
    s = state(6_000, 9_000, 20_000, cubic=(6, 9))
    check(s, 15_000, 20_000, 3_000, 4_200_000_000, 6)


def test_the_threshold_does_not_rise() -> None:
    """19,000 is below the recovery point, although 27,000 bytes have been sent."""
    s = state(8_000, 3_000, 20_000, cubic=(8, 3))
    check(s, 8_000, 27_000, 3_000, 3 * SEG, 8)


# 3. The same segment again


@pytest.mark.parametrize("duplicate", [False, True])
def test_a_second_expiry_holds_both(duplicate: bool) -> None:
    s = recovery(50)
    expire(s, 60_000, 60_000)
    if duplicate:
        # It changes no window outside a fast recovery.
        s.dctcp.on_ack(1, 0, 60_000, False)
    check(s, 60_000, 60_000, 5_000, 9_800_000_000, 14)


def test_a_thousand_duplicates() -> None:
    s = recovery(1_000)
    assert s.cubic.cwnd_scaled == 1_014 * SEG
    check(s, 1_014_000, 1_014_000, 5_000, 9_800_000_000, 14)
    check(s, 1_014_000, 1_014_000, 5_000, 9_800_000_000, 14)


# 4. An ordinary timeout


def test_an_ordinary_timeout_may_raise_the_threshold() -> None:
    # SND.UNA has reached recover. The old threshold of 3,000 no longer caps the cut.
    check(state(10_000, 3_000, 20_000, cubic=(10, 3)), 10_000, 30_000, 5_000, 7 * SEG, 10)


def test_an_ordinary_timeout_with_many_windows_outstanding() -> None:
    s = state(63_000, 63_000, 0, cubic=(63, 63))
    check(s, 1_490_000, 1_490_000, 31_500, 44_100_000_000, 63)


def test_a_first_window_of_one_segment_is_no_repeat() -> None:
    check(state(1_000, 65_535, 0, cubic=(1, 65.535)), 1_000, 1_000, 2_000, 2 * SEG, 1)


def test_after_the_full_ack() -> None:
    """Of 40,000 bytes still outstanding the deflated windows cover only 10,000 and 14,000."""
    s = recovery(50)
    s.reno.dupack_over()
    s.cubic.ack_received_bytes(20_000, 1, 1)
    s.cubic.dupack_over(1)
    s.dctcp._last_ack = 0
    s.dctcp.on_ack(1, 20_000, 60_000, False)
    assert s.dctcp.recovery_high_sequence == 20_000
    check(s, 40_000, 60_000, 5_000, 9_800_000_000, 14)


def test_what_a_timeout_interrupted_is_forgotten_after_it() -> None:
    """The next loss is an ordinary one: half or 0.7 of the flight, although both are higher."""
    s = recovery(50)
    expire(s, 60_000, 60_000)
    for cc, threshold in ((s.reno, 20_000), (s.cubic, 28_000)):
        cc.cwnd = 40_000
        cc.set_before_control(2, 40_000)
        cc.timer_expired()
        assert cc.ssthresh == threshold


# The sender tells its controller about these cases


class Sender:
    """A sender whose ACKs are written by hand."""

    def __init__(self, cc: CongestionControl, size: int = 100_000) -> None:
        self.env = simpy.Environment()
        self.cc = cc
        self.sent: list[int] = []
        self.sender = TCPPacketGenerator(self.env, Flow(0, "a", "b", size=size), cc)
        self.sender.out = self
        self.env.run(until=0.1)

    def put(self, packet: Packet) -> None:
        self.sent.append(packet.packet_id)

    def ack(self, number: int, times: int = 1) -> None:
        for _ in range(times):
            packet = Packet(self.env.now, 40, 0, flow_id=self.sender._ack_id)
            packet.ack, packet.sent_time = number, self.env.now
            self.sender.put(packet)

    def expire(self) -> None:
        """Run until the timer has expired once more."""
        rto = self.sender.rto_ns
        while self.sender.rto_ns == rto:
            self.env.step()


@dataclass
class Expected:
    threshold: float
    held: float
    after_progress: float
    prior: tuple[float, float, float] | None


def test_reno_fast_retransmit_after_recovery() -> None:
    cc = TCPReno(mss=1000, cwnd=534_000)
    s = Sender(cc, size=534_000)
    s.ack(100_000)
    cc.cwnd = cc.ssthresh = 32_500
    assert s.sender.bytes_in_flight == 434_000
    s.ack(100_000, 3)
    assert s.sent[-1] == 100_000
    assert (cc.ssthresh, cc.cwnd, s.sender.recovery_high_sequence) == (16_250, 19_250, 534_000)


def test_cubic_fast_retransmit_after_recovery() -> None:
    cc = TCPCubic(mss=1000, cwnd=229_000)
    s = Sender(cc, size=229_000)
    s.ack(100_000)
    cc.cwnd_scaled = cc.ssthresh_scaled = 46_200_000_000
    cc.w_max_scaled = 66_870_000_000
    assert s.sender.bytes_in_flight == 129_000
    s.ack(100_000, 3)
    assert s.sent[-1] == 100_000
    assert s.sender.recovery_high_sequence == 229_000
    assert (cc.ssthresh_scaled, cc.cwnd_scaled) == (32_340_000_000, 35_340_000_000)
    assert (cc.w_last_max_scaled, cc.w_max_scaled) == (46_200_000_000, 39_270_000_000)


@pytest.mark.parametrize(
    ("cc", "expected"),
    [
        (TCPReno(mss=1000, cwnd=20_000), Expected(5_000, 5_000, 2_000, None)),
        (DCTCP(mss=1000, cwnd=20_000), Expected(5_000, 5_000, 2_000, None)),
        (TCPCubic(mss=1000, cwnd=20_000), Expected(9_800, 9_800, 2_000, (14, 14, 2))),
    ],
)
def test_a_sender_whose_retransmission_is_lost(cc: CongestionControl, expected: Expected) -> None:
    """20 segments, then 50 duplicate ACKs that release new data, but the hole stays."""
    s = Sender(cc)
    s.ack(0, 50)
    assert s.sender.bytes_in_flight > 40_000

    seen, prior = [], []
    for step in range(3):
        if step == 2:
            s.ack(1_000)
        s.expire()
        assert s.cc.cwnd == 1_000
        seen.append(s.cc.ssthresh)
        prior.append(getattr(s.cc, "W_last_max", None))
    assert seen == list(astuple(expected)[:3])
    assert expected.prior is None or tuple(prior) == expected.prior


@pytest.mark.parametrize(
    ("cc", "percent"),
    [
        (TCPReno(mss=1000, cwnd=20_000), 50),
        (DCTCP(mss=1000, cwnd=20_000), 50),
        (TCPCubic(mss=1000, cwnd=20_000), 70),
    ],
)
def test_a_sender_at_the_recovery_point(cc: CongestionControl, percent: int) -> None:
    """The ACK covers exactly what was sent before the loss, so the repair is over."""
    s = Sender(cc)
    s.ack(0, 50)
    s.ack(20_000)
    flight = s.sender.bytes_in_flight
    assert flight > 30_000
    window = cc.cwnd
    s.expire()
    assert cc.ssthresh == window * percent // 100


def test_a_controller_without_the_hook_still_works() -> None:
    class Fixed:
        mss, cwnd = 1000, 20_000
        timeouts = 0

        def consecutive_dupacks_received(self) -> None:
            pass

        def more_dupacks_received(self) -> None:
            pass

        def timer_expired(self) -> None:
            self.timeouts += 1

    cc = Fixed()
    s = Sender(cc)  # ty: ignore[invalid-argument-type]
    s.ack(0, 5)
    s.expire()
    assert cc.timeouts == 1
