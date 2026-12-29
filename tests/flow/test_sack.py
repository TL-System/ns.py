"""TCP with SACK: worked cases, computed by hand from RFC 2018 and RFC 6675.

The numbers are bytes and nanoseconds, and a segment has 1,000 bytes. A range (a, b) holds the bytes
from a to b - 1. A segment is (first byte, size, whether its bytes were sent before).
"""

from random import Random

import pytest

from ns.flow.cc import CongestionControl, TCPReno
from ns.flow.cubic import TCPCubic
from ns.flow.dctcp import DCTCP
from ns.flow.sack import (
    SackControl,
    SackReceiver,
    SackSender,
    byte_count,
    is_lost,
    option_bytes,
    pipe,
    update,
)

SECOND = 1_000_000_000
SEG = TCPCubic.scale


# 1. The receiver


def replies(receiver, arrivals):
    """The blocks after each segment, with the ACK number and the size of the ACK."""
    seen = []
    for start, stop in arrivals:
        receiver.receive(start, stop)
        seen.append((receiver.frontier, receiver.blocks, 40 + option_bytes(len(receiver.blocks))))
    return seen


def test_rfc_2018_case_1_the_first_four_segments_arrive():
    arrivals = [(5000, 5500), (5500, 6000), (6000, 6500), (6500, 7000)]
    assert replies(SackReceiver(5000), arrivals) == [
        (5500, [], 40),
        (6000, [], 40),
        (6500, [], 40),
        (7000, [], 40),
    ]


def test_rfc_2018_case_2_the_first_segment_is_lost():
    arrivals = [(start, start + 500) for start in range(5500, 9000, 500)]
    assert replies(SackReceiver(5000), arrivals) == [
        (5000, [(5500, stop)], 52) for stop in range(6000, 9500, 500)
    ]


def test_rfc_2018_case_3_every_other_segment_is_lost():
    arrivals = [(5000, 5500), (6000, 6500), (7000, 7500), (8000, 8500), (6500, 7000), (5500, 6000)]
    assert replies(SackReceiver(5000), arrivals) == [
        (5500, [], 40),
        (5500, [(6000, 6500)], 52),
        (5500, [(7000, 7500), (6000, 6500)], 60),
        (5500, [(8000, 8500), (7000, 7500), (6000, 6500)], 68),
        (5500, [(6000, 7500), (8000, 8500)], 60),
        (7500, [(8000, 8500)], 52),
    ]


def test_an_ack_has_room_for_four_of_five_blocks():
    starts = [9000, 7000, 5000, 3000, 1000]
    arrivals = [(start, start + 500) for start in starts] + [(0, 1000)]
    a, b, c, d, e = [(start, start + 500) for start in starts]
    assert replies(SackReceiver(), arrivals) == [
        (0, [a], 52),
        (0, [b, a], 60),
        (0, [c, b, a], 68),
        (0, [d, c, b, a], 76),
        (0, [e, d, c, b], 76),
        # The first block is acknowledged, so the fifth is reported again.
        (1500, [d, c, b, a], 76),
    ]


def test_a_segment_arrives_twice():
    receiver = SackReceiver(1000, [(5000, 6000), (2000, 4000)])
    # Beyond the gap, its block becomes the first one. Below the frontier, nothing changes.
    assert (
        replies(receiver, [(3000, 4000), (0, 1000)])
        == [(1000, [(2000, 4000), (5000, 6000)], 60)] * 2
    )


# 2. The scoreboard


def test_update_ignores_the_order_and_bytes_outside_the_window():
    blocks = [(8000, 9500), (4000, 5000), (5000, 6000)]
    assert update(2000, 9000, [(1000, 3000)], blocks) == [(2000, 3000), (4000, 6000), (8000, 9000)]


@pytest.mark.parametrize(
    ("sacked", "seq", "lost"),
    [
        # Exactly two segments above are not enough, one byte more is.
        ([(1000, 3000)], 0, False),
        ([(1000, 3001)], 0, True),
        # Three separate ranges are enough, however small. Two are not.
        ([(1000, 1001), (2000, 2001), (3000, 3001)], 0, True),
        ([(1000, 1001), (2000, 2001), (3000, 3001)], 1500, False),
    ],
)
def test_is_lost(sacked, seq, lost):
    assert is_lost(1000, sacked, seq) == lost


def test_pipe():
    # Bytes 0 to 999 are lost and were sent again: once. 4000 to 4999 are not lost and were sent
    # again: twice. 6000 to 7999 are not lost: once.
    assert pipe(1000, [(1000, 4000), (5000, 6000)], 0, 8000, 5000, 0) == 1000 + 2000 + 2000


# 3. The sender


def reno(cwnd, **settings):
    """Reno in slow start with a window of `cwnd` bytes."""
    cc = TCPReno(mss=1000, cwnd=cwnd)
    for name, value in settings.items():
        setattr(cc, name, value)
    return cc


def flow(una, nxt, cc, total=100_000):
    """An established flow with the bytes from `una` to `nxt - 1` outstanding."""
    s = SackSender(total, cc)
    s.una, s.nxt, s.timer_ns = una, nxt, 777
    return s


def ack(s, edge, blocks=(), ece=False, now=1000):
    # A sample of the round-trip time replaces a doubled timeout. The smallest one is 1 s.
    if edge > s.una:
        s.rto_ns = SECOND
    return s.on_ack(edge, list(blocks), now, max(now, 1), ece)


def run(s, acks):
    return [ack(s, *a) for a in acks]


def view(s):
    return (s.una, s.nxt, s.sacked, s.mode, s.control.duplicate_acks, s.control.window)


def recovering(una, nxt, recovery_point, cwnd, sacked, total=100_000):
    """A sender in a recovery. The first segment was sent again."""
    s = flow(una, nxt, reno(cwnd, ssthresh=cwnd), total)
    s.control.in_recovery, s.control.recovery_point = True, recovery_point
    s.control.duplicate_acks = 3
    s.sacked, s.high_rxt, s.rescue_rxt = sacked, 1000, 1000
    return s


# Ten segments are outstanding with a window of ten. Those at 0 and 4000 are lost.
TWO_LOSSES = [
    # Limited Transmit, pipe = 9000 each time.
    (0, [(1000, 2000)]),
    (0, [(1000, 3000)]),
    # The third duplicate. FlightSize is 12000 - 2000, so the window is 5000. Pipe = 9000.
    (0, [(1000, 4000)]),
    # Pipe is 8000, 7000 and then 5000: 4000 is lost once 3000 bytes above it have arrived.
    (0, [(5000, 6000), (1000, 4000)]),
    (0, [(5000, 7000), (1000, 4000)]),
    (0, [(5000, 8000), (1000, 4000)]),
    # Pipe = 4000. NextSeg (1) sends 4000.
    (0, [(5000, 9000), (1000, 4000)]),
    # Pipe = 4000. NextSeg (2) sends new data.
    (0, [(5000, 10000), (1000, 4000)]),
    (0, [(5000, 11000), (1000, 4000)]),
    (0, [(5000, 12000), (1000, 4000)]),
    # A partial ACK. Pipe = 4000. New data.
    (4000, [(5000, 12000)]),
    # RecoveryPoint is reached exactly. FlightSize is 4000: one segment fits into 5000.
    (12000, []),
]


def test_two_losses_in_one_window():
    s = flow(0, 10000, reno(10000))
    assert run(s, TWO_LOSSES) == [
        [(10000, 1000, False)],
        [(11000, 1000, False)],
        [(0, 1000, True)],
        [],
        [],
        [],
        [(4000, 1000, True)],
        [(12000, 1000, False)],
        [(13000, 1000, False)],
        [(14000, 1000, False)],
        [(15000, 1000, False)],
        [(16000, 1000, False)],
    ]


@pytest.mark.parametrize(
    ("count", "expected"),
    [
        (2, (0, 12000, [(1000, 3000)], "ordinary", 2, 10000)),
        (3, (0, 12000, [(1000, 4000)], "recovery", 3, 5000)),
        (11, (4000, 16000, [(5000, 12000)], "recovery", 0, 5000)),
        (12, (12000, 17000, [], "ordinary", 0, 5000)),
    ],
)
def test_two_losses_state(count, expected):
    s = flow(0, 10000, reno(10000))
    run(s, TWO_LOSSES[:count])
    assert view(s) == expected


def test_step_2_one_ack_that_reports_3000_bytes_starts_the_recovery():
    s = flow(0, 10000, reno(10000))
    assert ack(s, 0, [(1000, 4000)]) == [(0, 1000, True)]
    assert view(s) == (0, 10000, [(1000, 4000)], "recovery", 1, 5000)


@pytest.mark.parametrize(("window", "threshold"), [(5000, 2500), (1000, 2000)])
def test_step_1_three_duplicates_of_100_bytes_start_the_recovery(window, threshold):
    s = flow(0, 5000, reno(window))
    acks = [(0, [(1000, 1100)]), (0, [(1000, 1200)]), (0, [(1000, 1300)])]
    assert run(s, acks) == [[], [], [(0, 1000, True)]]
    assert view(s) == (0, 5000, [(1000, 1300)], "recovery", 3, threshold)
    # The segment at 0 is not lost and was sent again, so it counts twice: 2000 + 3700.
    assert pipe(1000, s.sacked, 0, 5000, s.high_rxt, 0) == 5700


COPIES = [(1000, [(2000, 3000)]), (1000, [(2000, 3000)]), (0, [(4000, 5000), (2000, 3000)])]


def test_the_same_ack_twice_and_an_old_ack():
    s = flow(0, 10000, reno(10000))
    assert run(s, COPIES) == [
        # New bytes and a duplicate: two segments by the window, and one of Limited Transmit.
        [(10000, 1000, False), (11000, 1000, False), (12000, 1000, False)],
        # The copy reports nothing new.
        [],
        # Older than 1000, but it reports bytes that were not SACKed before.
        [(13000, 1000, False)],
    ]
    assert view(s) == (1000, 14000, [(2000, 3000), (4000, 5000)], "ordinary", 2, 11000)


def test_limited_transmit_counts_only_what_goes_beyond_the_window():
    s = flow(0, 10000, reno(10000))
    run(s, COPIES[:1])
    assert s.limited == 1000


def test_next_seg_3_sends_a_hole_that_is_not_lost():
    s = flow(0, 6000, reno(6000), 6000)
    acks = [(0, [(1000, 4000)]), (0, [(5000, 6000), (1000, 4000)])]
    assert run(s, acks) == [[(0, 1000, True)], [(4000, 1000, True)]]
    assert pipe(1000, s.sacked, 0, 6000, s.high_rxt, 0) == 3000


def test_next_seg_4_sends_the_rescue_segment_once():
    s = flow(0, 6000, reno(6000), 6000)
    assert run(s, [(0, [(1000, 5000)]), (5000, [])]) == [[(0, 1000, True)], [(5000, 1000, True)]]
    assert (s.high_rxt, s.rescue_rxt) == (1000, 6000)


def test_next_seg_4_at_equality():
    # HighACK = RescueRxt = 999: no rescue.
    s = recovering(0, 7500, 7500, 5000, [(1000, 5000)], 7500)
    assert ack(s, 1000) == []

    # One byte more. Rule (1) first sends 1001 to 1999. Pipe is then 2500 + 999, and the last 1000
    # bytes of the hole from 5000 to 7499 are the rescue.
    s = recovering(0, 7500, 7500, 5000, [(2000, 5000)], 7500)
    assert ack(s, 1001, [(2000, 5000)]) == [(1001, 999, True), (6500, 1000, True)]


def test_step_c_needs_room_for_a_whole_segment():
    # Pipe is 1000 + 5000.
    assert recovering(0, 10000, 10000, 6999, [(1000, 5000)]).recover_more() == []
    s = recovering(0, 10000, 10000, 7000, [(1000, 5000)])
    assert s.recover_more() == [(10000, 1000, False)]


def test_the_ack_that_ends_a_recovery_is_no_duplicate():
    s = recovering(0, 7000, 5000, 5000, [(1000, 4000)])
    assert ack(s, 5000, [(6000, 7000)]) == [
        (7000, 1000, False),
        (8000, 1000, False),
        (9000, 1000, False),
    ]
    # The scoreboard stays, and the next ACK counts.
    assert view(s) == (5000, 10000, [(6000, 7000)], "ordinary", 0, 5000)
    assert ack(s, 5000, [(6000, 8000)]) == [(10000, 1000, False), (11000, 1000, False)]
    assert view(s) == (5000, 12000, [(6000, 8000)], "ordinary", 1, 5000)


# 4. The timeout


def expired():
    """The timer expires after ACK 7 of TWO_LOSSES: the segment at 0 was lost again."""
    s = flow(0, 10000, reno(10000))
    run(s, TWO_LOSSES[:7])
    return s, s.on_timeout(1000 + SECOND)


def test_timeout_in_a_recovery():
    s, sent = expired()
    assert sent == [(0, 1000, True)]
    assert view(s) == (0, 12000, [], "after_timeout", 0, 1000)
    assert (s.control.recovery_point, s.rto_ns, s.timer_ns) == (
        12000,
        2 * SECOND,
        1000 + 3 * SECOND,
    )
    # 12000 bytes are not acknowledged, but the window lets only 5000 be in the network.
    assert s.control.cc.ssthresh == 2500


def test_the_expiry_of_an_earlier_timer_does_nothing():
    s = flow(0, 10000, reno(10000))
    run(s, TWO_LOSSES[:7])
    before = view(s)
    assert s.on_timeout(777) == []
    assert view(s) == before


def test_slow_start_fills_the_holes_after_a_timeout():
    s, _ = expired()
    # The window is 2000: 4000 is the only hole below RecoveryPoint. Then new data.
    assert ack(s, 4000, [(5000, 12000)]) == [(4000, 1000, True), (12000, 1000, False)]
    # More than two segments are SACKed above 4000, but no recovery starts before RecoveryPoint.
    assert ack(s, 4000, [(5000, 13000)]) == [(13000, 1000, False)]
    assert view(s) == (4000, 14000, [(5000, 13000)], "after_timeout", 2, 2000)
    # Past RecoveryPoint. The window is the threshold of 2500, and 1000 bytes are outstanding.
    assert ack(s, 13000) == [(14000, 1000, False), (15000, 500, False)]
    assert view(s) == (13000, 15500, [], "ordinary", 0, 2500)


def test_a_retransmission_is_lost_and_new_data_goes_on():
    s = flow(0, 10000, reno(10000))
    run(s, [(0, [(1000, stop)]) for stop in (4000, 10000, 14000, 18000, 22000, 26000)])
    assert view(s) == (0, 30000, [(1000, 26000)], "recovery", 1, 5000)
    assert s.control.cc.ssthresh == 5000

    # Of the 30000 bytes, 5000 are in the network. The threshold does not rise to 15000.
    assert s.on_timeout(1000 + SECOND) == [(0, 1000, True)]
    assert view(s) == (0, 30000, [], "after_timeout", 0, 1000)
    assert s.control.cc.ssthresh == 2500


def test_the_timer_expires_again_for_the_same_segment():
    s, _ = expired()
    assert s.on_timeout(1000 + 3 * SECOND) == [(0, 1000, True)]
    assert (s.control.cc.ssthresh, s.rto_ns) == (2500, 4 * SECOND)


def test_a_retransmission_is_lost_after_a_timeout():
    s, _ = expired()
    run(s, [(4000, [(5000, 12000)]), (4000, [(5000, 13000)])])
    assert (s.nxt - s.una, s.control.cc.ssthresh) == (10000, 2500)
    assert s.on_timeout(1000 + SECOND) == [(4000, 1000, True)]
    assert s.control.cc.ssthresh == 2000


def test_cubic_remembers_the_window_of_the_last_cut():
    """If the threshold is held, so is the window from before it (RFC 9438 section 4.1.2)."""
    cubic = TCPCubic(mss=1000, cwnd=20_000)
    control = SackControl(cubic)
    control.timeout(20_000, 20_000, SECOND, may_rise=True, hold=False)
    assert (cubic.ssthresh, cubic.W_last_max) == (14_000, 20)
    control.timeout(1_000, 20_000, 3 * SECOND, may_rise=False, hold=True)
    assert (cubic.ssthresh, cubic.W_last_max) == (14_000, 20)


def test_the_threshold_does_not_rise_after_a_timeout():
    s = flow(0, 20000, reno(8000, ssthresh=3000))
    s.control.recovery_point = 20000
    s.on_timeout(777)
    assert s.control.cc.ssthresh == 3000


def test_a_timeout_outside_a_recovery_can_raise_the_threshold():
    s = flow(0, 10000, reno(10000, ssthresh=3000))
    s.on_timeout(777)
    assert s.control.cc.ssthresh == 5000


@pytest.mark.parametrize(
    ("controller", "threshold"), [(TCPReno, 31_500), (DCTCP, 31_500), (TCPCubic, 44_100)]
)
def test_sack_limits_even_an_ordinary_timeout_to_one_window(controller, threshold):
    cc = controller(mss=1000, cwnd=63_000, ssthresh=63_000)
    s = flow(0, 1_490_000, cc, total=1_490_000)
    assert s.on_timeout(777) == [(0, 1000, True)]
    assert cc.ssthresh == threshold
    assert s.on_timeout(777 + 2 * SECOND) == [(0, 1000, True)]
    assert cc.ssthresh == threshold
    if isinstance(cc, TCPCubic):
        assert cc.w_last_max_scaled == 63 * SEG


@pytest.mark.parametrize(
    ("edge", "mode", "window", "sent"),
    [
        (12000, "recovery", 2000, [(12000, 1000, True), (16000, 1000, False)]),
        (
            11000,
            "after_timeout",
            3000,
            [(11000, 1000, True), (16000, 1000, False), (17000, 1000, False)],
        ),
    ],
)
def test_the_next_recovery_starts_at_the_recovery_point(edge, mode, window, sent):
    # After a timeout with RecoveryPoint + 1 = 12000, new data up to 15999 was sent.
    s = flow(10000, 16000, reno(2000))
    s.control.recovery_point = 12000
    assert ack(s, edge, [(13000, 16000)]) == sent
    assert (s.mode, s.control.window) == (mode, window)


# 5. The three controllers


def test_reno_keeps_two_segments():
    s = flow(0, 3000, reno(3000))
    ack(s, 0, [(1000, 3000)])
    assert s.control.window == 3000

    s = flow(0, 3000, reno(3000))
    s.enter(1000)
    assert s.control.window == 2000


def cubic():
    cc = TCPCubic(mss=1000)
    cc.cwnd_scaled, cc.w_max_scaled, cc.epoch_start_ns, cc.srtt_ns = 10 * SEG, 12 * SEG, 0, 1000
    # In congestion avoidance.
    cc.ssthresh_scaled = 10 * SEG
    return cc


def test_cubic_cuts_to_seven_tenths():
    cc = cubic()
    s = flow(0, 10000, cc)
    assert ack(s, 0, [(1000, 4000)]) == [(0, 1000, True)]
    assert (cc.cwnd_scaled, cc.ssthresh_scaled) == (7 * SEG, 7 * SEG)
    # It was 10 and the last peak 12, so the new peak is 8.5.
    assert (cc.w_max_scaled, cc.w_last_max_scaled) == (8_500_000_000, 10 * SEG)
    assert (cc.srtt_ns, cc.k_ns, cc.w_est_scaled, cc.epoch_start_ns) == (1000, 0, 0, None)
    assert (s.mode, s.control.recovery_point, s.control.duplicate_acks) == ("recovery", 10000, 1)

    # The recovery ends at exactly seven segments.
    assert ack(s, 10000) == [(10000 + 1000 * i, 1000, False) for i in range(7)]
    assert cc.epoch_start_ns == 1000


def test_cubic_timeout_in_the_recovery():
    cc = cubic()
    s = flow(0, 10000, cc)
    ack(s, 0, [(1000, 4000)])
    s.on_timeout(1000 + SECOND)
    assert cc.ssthresh_scaled == 4_900_000_000


def test_cubic_two_successive_windows():
    """Losses at 8000, 17000 and 19000. The second recovery covers only 6300 of 10000 bytes."""
    cc = TCPCubic(mss=1000)
    s = SackSender(29_000, cc)
    s.begin(0)
    for edge in range(1000, 9000, 1000):
        ack(s, edge)
    for stop in range(10000, 18000, 1000):
        ack(s, 8000, [(9000, stop)])
    ack(s, 8000, [(18000, 19000), (9000, 17000)])
    ack(s, 17000, [(18000, 19000)])
    for stop in range(21000, 26000, 1000):
        ack(s, 17000, [(20000, stop), (18000, 19000)])
    ack(s, 19000, [(20000, 25000)])
    assert view(s) == (19000, 29000, [(20000, 25000)], "ordinary", 0, 6300)
    assert ack(s, 19000, [(20000, 26000)]) == [(19000, 1000, True)]
    assert view(s) == (19000, 29000, [(20000, 26000)], "recovery", 1, 4410)
    assert cc.cwnd_scaled == cc.ssthresh_scaled == 4_410_000_000
    assert (cc.w_max_scaled, cc.w_last_max_scaled) == (5_355_000_000, 6_300_000_000)
    assert (cc.srtt_ns, s.control.recovery_point) == (1000, 29000)


def test_dctcp_cuts_as_reno_and_goes_on_measuring():
    cc = DCTCP(mss=1000, cwnd=10000)
    cc.alpha_q16, cc.window_end, cc.bytes_acked, cc.bytes_marked = 32768, 3000, 500, 0
    s = flow(0, 10000, cc)
    ack(s, 0, [(1000, 4000)])
    assert (cc.cwnd, cc.ssthresh, s.mode, s.control.recovery_point) == (
        5000,
        5000,
        "recovery",
        10000,
    )
    assert (cc.alpha_q16, cc.window_end, cc.bytes_acked, cc.bytes_marked) == (32768, 3000, 500, 0)

    # A partial ACK with ECE ends the observation window: 4500 bytes, 4000 of them marked.
    ack(s, 4000, ece=True)
    assert (cc.alpha_q16, cc.window_end, cc.bytes_acked, cc.bytes_marked) == (34360, 10000, 0, 0)
    assert (cc.cwnd, s.mode, s.control.duplicate_acks) == (5000, "recovery", 0)


def test_dctcp_marks_first_then_a_loss_in_the_same_window():
    cc = DCTCP(mss=1000, cwnd=10000)
    s = flow(0, 10000, cc)
    acks = [
        *[(1000, [], True), (2000,), (3000,), (4000,), (5000,)],
        *[(5000, [(6000, stop)]) for stop in (7000, 8000, 9000)],
    ]
    # The first ACK halves the window. The third duplicate leaves it at 5000.
    assert run(s, acks) == [
        [],
        [],
        [],
        [],
        [],
        [(10000, 1000, False)],
        [(11000, 1000, False)],
        [(5000, 1000, True), (12000, 1000, False)],
    ]
    assert view(s) == (5000, 13000, [(6000, 9000)], "recovery", 3, 5000)
    assert (cc.ssthresh, s.control.recovery_point, s.high_rxt, s.rescue_rxt) == (
        5000,
        12000,
        6000,
        6000,
    )


@pytest.mark.parametrize(("marked", "window"), [(5000, 5000), (5001, 10000)])
def test_dctcp_cuts_again_from_the_end_of_the_marked_window(marked, window):
    s = flow(5000, 15000, DCTCP(mss=1000, cwnd=10000))
    s.marked = marked
    ack(s, 5000, [(6000, 9000)])
    assert s.control.window == window


# 6. The start and the timer


def test_the_start_sends_the_initial_window():
    s = SackSender(100_000, reno(2000))
    assert s.begin(5) == [(0, 1000, False), (1000, 1000, False)]
    assert s.timer_ns == 5 + SECOND
    assert SackSender(1500, reno(2000)).begin(5) == [(0, 1000, False), (1000, 500, False)]


@pytest.mark.parametrize(
    ("una", "edge", "blocks", "timer"),
    [
        # A duplicate leaves the timer alone.
        (0, 0, [(1000, 2000)], 777),
        # The start of a recovery sends the segment at SND.UNA, so the timer restarts.
        (0, 0, [(1000, 4000)], 1000 + SECOND),
        # So does an ACK of new bytes. It stops when nothing is outstanding.
        (0, 1000, [], 1000 + SECOND),
        (9000, 10000, [], None),
    ],
)
def test_the_timer(una, edge, blocks, timer):
    s = flow(una, 10000, reno(10000), 10000 if timer is None else 100_000)
    ack(s, edge, blocks)
    assert s.timer_ns == timer


# Beyond the worked cases


def test_a_threshold_of_one_segment_still_ends_slow_start_after_a_timeout():
    """Marks can bring the threshold of DCTCP to one segment, which is also the window then."""
    cc = DCTCP(mss=1000, cwnd=1000, ssthresh=1000)
    s = flow(0, 5000, cc)
    s.control.recovery_point = 5000
    s.on_timeout(777)
    assert (cc.cwnd, cc.ssthresh) == (1000, 1000)
    # Slow start ends at the threshold, and byte counting starts from zero.
    ack(s, 1000)
    assert (cc.cwnd, cc.ca_credit) == (1000, 0)
    ack(s, 2000)
    assert (cc.cwnd, cc.ca_credit) == (2000, 0)


def test_is_lost_and_pipe_agree_with_a_count_over_single_bytes():
    """RFC 6675 §4 defines both byte by byte."""
    rng = Random(0)
    for _ in range(300):
        smss = rng.randint(1, 6)
        nxt = rng.randint(1, 60)
        una = rng.randrange(nxt)
        high_rxt = rng.randint(una, nxt)
        blocks = [
            (start, start + rng.randint(1, 8))
            for start in rng.choices(range(nxt), k=rng.randint(0, 7))
        ]
        sacked = update(una, nxt, [], blocks)
        marked = {b for start, stop in blocks for b in range(start, stop) if una <= b < nxt}
        assert sum(stop - start for start, stop in sacked) == byte_count(sacked) == len(marked)
        assert marked == {b for start, stop in sacked for b in range(start, stop)}

        count = 0
        for b in range(una, nxt):
            if b in marked:
                continue
            above = {x for x in marked if x > b}
            runs = sum(x - 1 not in above for x in above)
            lost = runs >= 3 or len(above) > 2 * smss
            assert is_lost(smss, sacked, b) == lost
            count += (not lost) + (b < high_rxt)
        assert pipe(smss, sacked, una, nxt, high_rxt, 0) == count


def test_other_controllers_are_refused():
    class Other(CongestionControl):
        def ack_received(self, rtt=0, current_time=0):
            pass

    with pytest.raises(TypeError, match="TCPReno, TCPCubic or DCTCP"):
        SackControl(Other())
