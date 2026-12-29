"""NSCC: worked cases, computed by hand from section 3.6.13 of Ultra Ethernet 1.1.

Bytes and ns throughout.

**Network A** has the link rate and the round trip of the reference network of the specification
(100 Gbit/s, 12 us). A full packet has 4,000 bytes, and switches trim, so the target is 9 us. Then
BDP = 150,000, the largest window is 225,000, fi = 20,000, alpha = 4/3 bytes per ns, eta = 600 and
fi_scale = 1/4.

**Network B** has 400 Gbit/s, 8 us, packets of 4,096 bytes and no trimming.
"""

from copy import copy
from typing import Any

import pytest

from ns.flow.nscc import NSCC, decreased, received_units, rtt_ns


def network_a(start: int = 0) -> NSCC:
    cc = NSCC(12_000)
    cc.start(100_000_000_000, 4_000, start, trimming=True)
    return cc


def network_b() -> NSCC:
    cc = NSCC(8_000)
    cc.start(400_000_000_000, 4_096, 0, trimming=False)
    return cc


def with_(cc: NSCC, **changes: Any) -> NSCC:
    """A copy with other values."""
    cc = copy(cc)
    for name, value in changes.items():
        assert hasattr(cc, name)
        setattr(cc, name, value)
    return cc


def changed(before: NSCC, after: NSCC) -> dict[str, Any]:
    """The variables that an event has changed, with their new values."""
    return {k: v for k, v in vars(after).items() if v != vars(before)[k]}


def ack(cc: NSCC, now: int, sent: int, marked: bool, *, resends: int = 0) -> NSCC:
    """An ACK of a packet that left at `sent`. 16 units are 4,096 bytes."""
    cc = copy(cc)
    cc.on_ack(now, 16, marked, False, 0, (sent, resends))
    return cc


# 1. Parameters


def test_1_the_parameters() -> None:
    a = network_a()
    assert (a.bdp, a.target_ns, a.qa_threshold_ns, a.max_wnd) == (150_000, 9_000, None, 225_000)
    assert (a.fi, a.eta, a.adjust_bytes) == (20_000, 600, 32_000)
    assert a.alpha_q16 == 87_381
    b = network_b()
    assert (b.bdp, b.target_ns, b.qa_threshold_ns, b.max_wnd) == (400_000, 8_000, 32_000, 600_000)
    assert (b.fi, b.eta, b.alpha_q16) == (54_613, 1_638, 238_609)


def test_1_the_largest_window_is_at_least_a_packet() -> None:
    # 1.5 * 12.5 bytes per ns * 200 ns is 3,750.
    assert network_a()._max_window(200) == 4_000


@pytest.mark.parametrize(
    "options",
    [
        {"base_rtt_ns": 0},
        {"base_rtt_ns": 2**32},
        {"base_rtt_ns": 1.5},
        {"base_rtt_ns": 1000, "target_qdelay_ns": 0},
        {"base_rtt_ns": 1000, "target_qdelay_ns": 2**32},
        {"base_rtt_ns": 1000, "qa_threshold_ns": 0},
        {"base_rtt_ns": 1000, "qa_threshold_ns": 2**64},
    ],
)
def test_1_refused(options: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="_ns"):
        NSCC(**options)


def test_1_a_window_that_is_too_large() -> None:
    cc = NSCC(2**31)
    with pytest.raises(ValueError, match="window"):
        cc.start(100_000_000_000, 4_000, 0, trimming=True)


def test_1_other_values() -> None:
    """Another target leaves the threshold of quick adapt as it is."""
    cc = NSCC(8_000, target_qdelay_ns=5_000)
    cc.start(400_000_000_000, 4_096, 0, trimming=False)
    assert (cc.target_ns, cc.qa_threshold_ns) == (5_000, 32_000)
    cc = NSCC(12_000, qa_threshold_ns=7)
    cc.start(100_000_000_000, 4_000, 0, trimming=True)
    assert (cc.target_ns, cc.qa_threshold_ns) == (9_000, 7)
    with pytest.raises(ValueError, match="each flow"):
        cc.start(100_000_000_000, 4_000, 0, trimming=True)


# 2. Start of a flow and the window


def test_2_the_start_and_the_window() -> None:
    cc = network_a(1_000)
    assert (cc.cwnd, cc.last_adjust_ns, cc.last_dec_ns) == (225_000, 1_000, 1_000)
    cc = network_a()
    assert with_(cc, inflight=221_000).can_send()
    assert not with_(cc, inflight=221_001).can_send()
    # A window of one packet: send when nothing is on its way.
    assert with_(cc, cwnd=4_000).can_send()
    assert not with_(cc, cwnd=4_000, inflight=1).can_send()
    cc.on_send(4_000)
    assert cc.inflight == 4_000


# 3. What the receiver counts. The second copy is in test_a_second_copy_does_not_count.


def test_3_units_of_256_bytes() -> None:
    assert [received_units(n) for n in (0, 1, 256, 257, 4_000)] == [0, 1, 1, 2, 16]


# 4. The round trip


@pytest.mark.parametrize(
    ("resends", "retransmission", "expected"),
    [(0, False, 15_000), (1, False, None), (1, True, 15_000), (2, True, None), (0, True, None)],
)
def test_4_the_round_trip(resends: int, retransmission: bool, expected: int | None) -> None:
    """It left at 1,000, the ACK arrives at 16,500, and the receiver held it for 500."""
    assert rtt_ns((1_000, resends), 16_500, 500, retransmission) == expected


def test_4_a_shorter_round_trip() -> None:
    before, after = network_a(), network_a()
    after._update_base_rtt(8_000)
    assert changed(before, after) == {"base_rtt_ns": 8_000, "max_wnd": 150_000}
    after = network_a()
    after._update_base_rtt(12_000)
    assert changed(before, after) == {}


# 5. The four cases, in the middle of a flow


MID = with_(
    network_a(),
    cwnd=100_000,
    inflight=50_000,
    qa_end_ns=60_000,
    last_adjust_ns=40_000,
    last_dec_ns=40_000,
)


def counted(delay: int) -> dict[str, Any]:
    """What each of these ACKs changes besides the reaction."""
    return {
        "inflight": 45_904,
        "achieved_bytes": 4_096,
        "received_bytes": 4_096,
        "bytes_ignored": 4_096,
        "prev_rcvd_units": 16,
        "avg_delay_q16": 65_536 * delay // 80,
    }


def test_5_no_mark_below_the_target() -> None:
    after = ack(MID, 50_000, 35_000, False)
    assert changed(MID, after) == counted(3_000) | {"inc_bytes": 32_767_875}


def test_5_no_mark_at_the_target() -> None:
    after = ack(MID, 50_000, 29_000, False)
    assert changed(MID, after) == counted(9_000) | {"inc_bytes": 81_920_000}
    assert ack(MID, 50_000, 29_001, False).inc_bytes == 5_461


def test_5_a_mark_below_the_target() -> None:
    assert changed(MID, ack(MID, 50_000, 29_001, True)) == counted(8_999)


def test_5_a_mark_above_the_target() -> None:
    late = with_(MID, avg_delay_q16=65_536 * 18_000)
    after = ack(late, 52_001, 22_001, True)
    assert (after.cwnd, after.last_dec_ns) == (60_600, 52_001)
    # Exactly one base round trip is not more than one.
    assert ack(late, 52_000, 22_000, True).cwnd == 100_600
    # The average delay is still low.
    assert ack(MID, 52_001, 22_001, True).cwnd == 100_600


def test_5_the_factor() -> None:
    assert decreased(100_000, 18_000, 9_000) == 60_000
    assert decreased(100_000, 24_000, 9_000) == 50_000
    assert decreased(100_000, 36_000, 9_000) == 50_000
    small = with_(MID, cwnd=5_000, avg_delay_q16=65_536 * 18_000)
    small._multiplicative_decrease(52_001)
    assert small.cwnd == 4_000


# 6. Fast increase


def fast(cc: NSCC, delay: int) -> NSCC:
    cc = copy(cc)
    cc._fast_increase(4_096, delay)
    return cc


def test_6_fast_increase() -> None:
    before = with_(MID, fi_count=98_000)
    expected = {"fi_count": 102_096, "cwnd": 101_024, "increase_mode": True}
    assert changed(before, fast(before, 999)) == expected
    before = with_(MID, fi_count=95_904)
    assert changed(before, fast(before, 0)) == {"fi_count": 100_000}


def test_6_a_delay_ends_it() -> None:
    before = with_(MID, fi_count=98_000, increase_mode=True)
    after = copy(before)
    after._proportional_increase(4_096, 1_000)
    assert changed(MID, after) == {"inc_bytes": 43_690_500}


def test_6_it_stops_at_the_largest_window() -> None:
    assert fast(with_(MID, cwnd=224_500, increase_mode=True), 0).cwnd == 225_000


# 7. When the increase is applied


def test_7_by_bytes() -> None:
    before = with_(MID, received_bytes=28_160)
    after = ack(before, 50_000, 35_000, False)
    assert changed(MID, after) == {
        k: v for k, v in counted(3_000).items() if k != "received_bytes"
    } | {"cwnd": 100_327}
    # 27,904 + 4,096 = 32,000 is not more than 32,000.
    assert ack(with_(MID, received_bytes=27_904), 50_000, 35_000, False).cwnd == 100_000


def test_7_by_time() -> None:
    after = ack(MID, 52_000, 31_000, False)
    assert changed(MID, after) == {
        k: v for k, v in counted(9_000).items() if k != "received_bytes"
    } | {"cwnd": 101_419, "last_adjust_ns": 52_000}


# 8. Quick adapt


CUT = with_(MID, achieved_bytes=8_192, inc_bytes=7, received_bytes=8_192)


def adapt(cc: NSCC, now: int, loss: bool, marked: bool, delay: int) -> tuple[bool, NSCC]:
    cc = copy(cc)
    return cc._quick_adapt(now, loss, marked, delay), cc


def nack(cc: NSCC, now: int, sent: int = 45_000) -> NSCC:
    cc = copy(cc)
    cc.on_nack(now, 4_000, False, (sent, 0))
    return cc


def test_8_the_first_look() -> None:
    before = with_(network_a(), achieved_bytes=4_096)
    done, after = adapt(before, 13_000, True, True, 0)
    assert not done
    assert changed(before, after) == {"achieved_bytes": 0, "qa_end_ns": 34_000}


def test_8_a_nack_at_the_end_of_the_interval() -> None:
    assert changed(CUT, nack(CUT, 60_000)) == {
        "cwnd": 8_192,
        "inflight": 46_000,
        "bytes_to_ignore": 46_000,
        "achieved_bytes": 0,
        "qa_end_ns": 81_000,
        "inc_bytes": 0,
        "received_bytes": 0,
        "avg_delay_q16": 65_536 * 12_000 // 80,
    }


def test_8_a_nack_before_it() -> None:
    early = nack(CUT, 59_999)
    assert changed(CUT, early) == {
        "cwnd": 96_000,
        "inflight": 46_000,
        "bytes_ignored": 4_000,
        "trigger_qa": True,
        "avg_delay_q16": 65_536 * 12_000 // 80,
    }
    # The next ACK without a mark, at 60,000, finds the trigger.
    assert ack(early, 60_000, 45_000, False).cwnd == 12_288


def test_8_the_gate() -> None:
    for achieved, cwnd in ((28_124, 28_124), (28_125, 100_000)):
        _, after = adapt(with_(MID, achieved_bytes=achieved), 60_000, True, True, 0)
        assert after.cwnd == cwnd


def test_8_marked_packets_that_were_on_their_way() -> None:
    before = with_(CUT, bytes_to_ignore=46_000, bytes_ignored=45_999)
    done, after = adapt(before, 62_000, False, True, 18_000)
    assert done
    assert changed(before, after) == {"inc_bytes": 0, "received_bytes": 0}
    assert not adapt(before, 59_999, False, False, 18_000)[0]
    assert not adapt(with_(before, bytes_ignored=46_000), 59_999, False, True, 18_000)[0]


def test_8_without_trimming_a_long_delay_is_enough() -> None:
    before = with_(network_b(), qa_end_ns=60_000, achieved_bytes=2_560)
    assert adapt(before, 60_000, False, True, 32_001)[1].cwnd == 4_096
    assert adapt(before, 60_000, False, True, 32_000)[1].cwnd == 600_000


# 9. Losses. Both reasons of a NACK call the same step.


def test_9_a_nack_lowers_the_base_round_trip() -> None:
    after = nack(CUT, 53_000)
    assert (after.base_rtt_ns, after.max_wnd) == (8_000, 150_000)
    # The sample of the delay is the configured round trip, not the measured one.
    assert after.avg_delay_q16 == 65_536 * 12_000 // 80


def test_9_an_inferred_loss() -> None:
    after = copy(CUT)
    after.on_inferred_loss(4_000)
    assert changed(CUT, after) == {"cwnd": 96_000, "inflight": 46_000, "bytes_ignored": 4_000}
    small = with_(CUT, cwnd=6_000)
    small.on_inferred_loss(4_000)
    assert small.cwnd == 4_000


# 10. ACKs that say little


def test_10_no_valid_round_trip() -> None:
    expected = {k: v for k, v in counted(0).items() if k != "avg_delay_q16"}
    assert changed(MID, ack(MID, 60_000, 45_000, True, resends=1)) == expected
    after = copy(MID)
    after.on_ack(60_000, 16, True, False, 0, None)
    assert changed(MID, after) == expected


def test_10_an_older_ack() -> None:
    older = with_(MID, avg_delay_q16=65_536 * 18_000, prev_rcvd_units=20)
    after = ack(older, 52_001, 22_001, True)
    assert (after.inflight, after.cwnd, after.prev_rcvd_units) == (50_000, 60_600, 20)


def test_10_a_time_before_the_record_counts_as_zero() -> None:
    """Not a numbered case: differences of times never fall below zero."""
    assert rtt_ns((1_000, 0), 1_200, 500, False) == 0
