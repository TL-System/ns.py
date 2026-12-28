"""Falcon's sender: the worked cases that come with its specification, computed by hand.

The page of Falcon 1.2.0 stands with each case, and the numbers are those of the sections there. The
receiver (sections 1 and 2) and the whole flow (9) are in tests/packet/test_roce_falcon.py.

Windows are Q16.16: 65536 is one packet. A packet of the sender is written as (place, left at, RACK
timer, timeouts, early), with place 0 in flight, 1 waiting to leave again, 2 waiting as a probe and 3
acknowledged, and timer 0 for none.
"""

from typing import Any

import pytest

from ns.demux.flow_label import FlowLabels
from ns.flow.falcon import Falcon, FalconWindow, Place, SentPacket
from ns.flow.plb import PLB
from ns.topos.routing import spray_flow_key

type Code = tuple[int, int, int, int, int]

ONE = 65_536


# Parameters and helpers


def config(**options: Any) -> Falcon:
    """20 packets of 1000 bytes. Delay target 10000 ns, first timeout 100000 ns, increase 1, largest
    cut one half, no smoothing. Lost packets are found by distance."""
    defaults: dict[str, Any] = {
        "base_target_ns": 10_000,
        "hop_ns": 0,
        "hops": 4,
        "min_cwnd": 0.01,
        "max_cwnd": 64,
        "ema_alpha": 1,
        "min_rto_ns": 100_000,
        "initial_fcwnd": 8,
        "initial_ncwnd": 16,
        "recovery": "distance",
        "min_tlp_ns": 5_000,
        "ack_request_log2": 2,
        "max_timeouts": 3,
        "max_early_retransmissions": 7,
    }
    return Falcon(**defaults | options)


def rack(**options: Any) -> Falcon:
    return config(recovery="rack_tlp", **options)


def fly(time: int, repeats: int = 0) -> SentPacket:
    """In flight since `time`, repeated so often by early retransmission."""
    return SentPacket(time, early=repeats)


def lost(time: int) -> SentPacket:
    return SentPacket(time, place=Place.WAITING, early=1)


def acked(time: int) -> SentPacket:
    return SentPacket(time, place=Place.ACKED)


def sender(
    packets: list[SentPacket],
    fcwnd: int | None = None,
    ncwnd: int | None = None,
    *,
    cc: Falcon | None = None,
    plb: PLB | None = None,
) -> FalconWindow:
    """A sender with these packets from PSN 0 on. The smoothed round trip is 10000 ns."""
    cc = cc or config()
    window = FalconWindow(cc, 20, plb)
    window.packets = packets
    window.departures = len(packets)
    cc.has_sample, cc.smoothed_rtt_ns, cc.smoothed_delay_ns = True, 10_000, 5_000
    if fcwnd is not None and ncwnd is not None:
        cc.fcwnd_q16, cc.ncwnd_q16 = fcwnd, ncwnd
    return window


def code(p: SentPacket) -> Code:
    return p.place.value, p.sent_ns, p.rack_due_ns or 0, p.timeouts, p.early


def view(s: FalconWindow) -> tuple[int, list[Code], int]:
    """Base, packets, `fcwnd`."""
    return s.base, [code(p) for p in s.packets], s.cc.fcwnd_q16


def reply(
    s: FalconWindow,
    base: int,
    t1: int,
    *,
    eack: int | None = None,
    own: bool = False,
    nack: bool = False,
    rtt: int = 10_000,
) -> FalconWindow:
    """A reply to a packet that left at `t1`. It was answered at once, and the round trip is 10000 ns."""
    s.on_reply(
        t1 + rtt,
        base=base,
        sent_ns=t1,
        turnaround_ns=0,
        rx_level=0,
        bitmap=eack,
        own=own,
        nack=nack,
    )
    return s


# 3. What may leave (pp. 70-71, 93-94)


def test_3_the_integer_part_of_fcwnd() -> None:
    """With 2.75 the second packet may leave, the third may not."""
    assert sender([fly(0)], 180_224, 1_048_576).choice() == (1, False)
    assert sender([fly(0), fly(80)], 180_224, 1_048_576).choice() is None


def test_3_below_one_packet() -> None:
    """One may be on its way. The gap is 10000 ns / 0.25."""
    assert sender([], 16_384, 1_048_576).choice() == (0, False)
    s = sender([fly(0)], 16_384, 1_048_576)
    assert s.choice() is None
    s.cc._pace(10_000)
    assert s.cc.gap == 40_000


def test_3_ncwnd_counts_packets_that_are_not_acknowledged() -> None:
    """Packets 1 and 2 of four are acknowledged, so 2 are left. `fcwnd` counts from the base."""
    packets = [fly(0), acked(80), acked(160), fly(240)]
    assert sender(packets, 524_288, 196_608).choice() == (4, False)
    assert sender(packets, 524_288, 131_072).choice() is None
    assert sender(packets, 262_144, 1_048_576).choice() is None


def test_3_a_repetition_counts_against_the_repeated_packets_only() -> None:
    assert sender([lost(0), fly(80), fly(160)], 524_288, 131_072).choice() == (0, False)


def test_3_a_third_repetition_waits() -> None:
    packets = [fly(0, 1), fly(80, 1), lost(160)]
    assert sender(packets, 524_288, 131_072).choice() is None
    assert sender(packets, 524_288, 196_608).choice() == (2, False)


def test_3_a_repetition_must_lie_below_the_base_plus_fcwnd() -> None:
    packets = [fly(0), fly(80), lost(160)]
    assert sender(packets, 131_072, 1_048_576).choice() is None
    assert sender(packets, 196_608, 1_048_576).choice() == (2, False)


def test_3_repetitions_in_the_order_of_the_psns() -> None:
    assert sender([fly(0), lost(80), lost(160)]).choice() == (1, False)


def test_3_the_bit_ar() -> None:
    """2^2: the fourth packet asks for an ACK (p. 71, p. 108). With a window of at most 2 packets
    each one does, and so do the last packet of the flow and a probe."""
    s = sender([])
    asks = []
    for departures in range(5):
        s.departures = departures
        asks.append(s.asks_for_ack(departures, False))
    assert asks == [False, False, False, True, False]
    assert sender([], 131_072, 1_048_576).asks_for_ack(0, False)
    assert not sender([], 131_073, 1_048_576).asks_for_ack(0, False)
    assert sender([]).asks_for_ack(19, False)
    assert sender([]).asks_for_ack(0, True)


# 4. Lost by distance (pp. 73-74)


def test_4_packet_0_is_lost_and_packet_1_is_a_tie() -> None:
    """First the event of the ACK: `fcwnd = 8 + 1/8`. Then that of the retransmission: half of it."""
    s = sender([fly(t) for t in (1000, 1080, 1160, 1240, 1320)])
    assert view(reply(s, 0, 1240, eack=8)) == (
        0,
        [(1, 1000, 0, 0, 1), (0, 1080, 0, 0, 0), (0, 1160, 0, 0, 0), (3, 1240, 0, 0, 0)]
        + [(0, 1320, 0, 0, 0)],
        266_240,
    )


def test_4_the_check_of_recency() -> None:
    """Packet 0 left again at 1240, with the packet that is answered: an RTT has passed. At 1241 it
    has not. A second repetition does not cut the window."""
    for time, expected in ((1240, (1, 1240, 0, 0, 2)), (1241, (0, 1241, 0, 0, 1))):
        s = sender([fly(time, 1), fly(1080), fly(1160), fly(1240)])
        reply(s, 0, 1240, eack=8)
        assert (code(s.packets[0]), s.cc.fcwnd_q16) == (expected, 532_480)


def test_4_a_plain_ack_starts_no_search() -> None:
    assert view(reply(sender([fly(1000), fly(1080)]), 1, 1000)) == (
        1,
        [(0, 1080, 0, 0, 0)],
        532_480,
    )


def test_4_five_packets_of_one_burst() -> None:
    """The first cuts the window from 8.125 to 4.0625, and the others come within one RTT of it."""
    s = reply(sender([fly(1000 + 80 * n) for n in range(8)]), 0, 1560, eack=128)
    assert [p.place.value for p in s.packets] == [1, 1, 1, 1, 1, 0, 0, 3]
    assert (s.cc.fcwnd_q16, s.cc.fabric_marker_ns) == (266_240, 11_560)


def test_4_the_fifth_repetition() -> None:
    """The window falls to its minimum of 0.01, and the gap to 10000 ns / 0.01."""
    s = reply(sender([fly(1000, 4), fly(1080), fly(1160), fly(1240)]), 0, 1240, eack=8)
    assert (code(s.packets[0]), s.cc.fcwnd_q16, s.cc.gap) == ((1, 1000, 0, 0, 5), 655, 1_000_550)


def test_4_own() -> None:
    """Packets 0, 2 and 3 are lost whatever the distance (p. 74). Packet 3 is the one that was
    dropped: its RTT has just passed. Packet 4 left later."""
    s = sender([fly(t) for t in (1000, 1080, 1160, 1240, 1320)])
    assert view(reply(s, 0, 1240, eack=2, own=True)) == (
        0,
        [(1, 1000, 0, 0, 1), (3, 1080, 0, 0, 0), (1, 1160, 0, 0, 1), (1, 1240, 0, 0, 1)]
        + [(0, 1320, 0, 0, 0)],
        266_240,
    )


# 5. RACK (pp. 74-75)


def test_5_rack_rto() -> None:
    """10000 + 0.25 * 10000. A fraction is rounded up."""
    cc = rack()
    assert (cc.rack_rto_ns(10_000, 10_000), cc.rack_rto_ns(10_000, 10_001)) == (12_500, 12_501)


def test_5_packets_that_left_before_the_answered_one_get_timers() -> None:
    s = sender([fly(t) for t in (1000, 1080, 1160, 1240, 1320)], cc=rack())
    assert view(reply(s, 0, 1240, eack=8)) == (
        0,
        [(0, 1000, 13_500, 0, 0), (0, 1080, 13_580, 0, 0), (0, 1160, 13_660, 0, 0)]
        + [(3, 1240, 0, 0, 0), (0, 1320, 0, 0, 0)],
        532_480,
    )
    assert s.due_ns() == 13_500


def test_5_the_timer_expires() -> None:
    """An early retransmission, not a timeout."""
    s = reply(sender([fly(1000), fly(1080), fly(1240)], cc=rack()), 0, 1240, eack=4)
    s.on_timer(13_499)
    rest = [(0, 1080, 13_580, 0, 0), (3, 1240, 0, 0, 0)]
    assert view(s) == (0, [(0, 1000, 13_500, 0, 0), *rest], 532_480)
    s.on_timer(13_500)
    assert view(s) == (0, [(1, 1000, 0, 0, 1), *rest], 266_240)


def test_5_a_tie() -> None:
    """Packet 0 left 12500 ns ago, so it is lost at once. Packet 1 left 12499 ns ago."""
    s = sender([fly(1000), fly(1001), fly(3500)], cc=rack())
    assert view(reply(s, 0, 3500, eack=4)) == (
        0,
        [(1, 1000, 0, 0, 1), (0, 1001, 13_501, 0, 0), (3, 3500, 0, 0, 0)],
        266_240,
    )


def test_5_the_bitmap_covers_128_packets() -> None:
    s = sender([], cc=rack())
    s.rack_xmit_ns = 1000
    assert [s.rack_sees(psn, fly(1000)) for psn in (127, 128)] == [True, False]


def test_5_own_finds_nothing_lost() -> None:
    s = sender([fly(1000), fly(1240)], cc=rack())
    assert view(reply(s, 0, 1240, eack=0, own=True)) == (
        0,
        [(0, 1000, 13_500, 0, 0), (0, 1240, 13_740, 0, 0)],
        524_288,
    )


# 6. The tail loss probe (p. 75)


def quiet() -> FalconWindow:
    """Two packets are on their way, and nothing happens for 20000 ns after 1080."""
    s = sender([fly(1000), fly(1080)], cc=rack())
    s.last_activity_ns, s.tlp_pto_ns = 1080, 20_000
    return s


def test_6_tlp_pto() -> None:
    assert (rack().tlp_pto_ns(10_000), rack().tlp_pto_ns(2_000)) == (20_000, 5_000)


def test_6_the_oldest_packet_is_the_probe() -> None:
    """It cuts the window. There is one probe until it leaves. The next time is then the timeout of
    packet 1."""
    s = quiet()
    assert s.due_ns() == 21_080
    s.on_timer(21_080)
    assert view(s) == (0, [(2, 1000, 0, 0, 1), (0, 1080, 0, 0, 0)], 262_144)
    assert s.due_ns() == 101_080


def test_6_the_probe_leaves_with_ar_and_er() -> None:
    s = quiet()
    s.on_timer(21_080)
    assert s.choice() == (0, True)
    assert s.on_frame(21_100) == (0, True, True)
    assert view(s) == (0, [(0, 21_100, 0, 0, 1), (0, 1080, 0, 0, 0)], 262_144)
    assert s.due_ns() == 41_100


def test_6_no_probe() -> None:
    """None before the first measurement, and none with the distance rule: only the timeout remains."""
    s = quiet()
    s.cc.has_sample = False
    assert s.due_ns() == 101_000
    s = sender([fly(1000), fly(1080)])
    s.last_activity_ns, s.tlp_pto_ns = 1080, 20_000
    assert s.due_ns() == 101_000


# 7. The timeout (p. 76, p. 92)


def test_7_one_timer_for_each_packet() -> None:
    """At 101000 ns packet 0 is lost and the window is halved. At 101080 ns packet 1 is lost, within
    one RTT of the cut: the window stays."""
    s = sender([fly(1000), fly(1080)])
    assert s.due_ns() == 101_000
    s.on_timer(100_999)
    assert view(s) == (0, [(0, 1000, 0, 0, 0), (0, 1080, 0, 0, 0)], 524_288)
    s.on_timer(101_000)
    assert view(s) == (0, [(1, 1000, 0, 1, 0), (0, 1080, 0, 0, 0)], 262_144)
    assert s.due_ns() == 101_080
    s.on_timer(101_080)
    assert view(s) == (0, [(1, 1000, 0, 1, 0), (1, 1080, 0, 1, 0)], 262_144)


def test_7_the_new_timeout_holds_for_the_packets_on_their_way() -> None:
    s = sender([fly(1000), fly(1080)])
    s.cc.smoothed_rtt_ns = 60_000
    s.on_timer(101_000)
    assert (s.cc.rto_ns, s.due_ns()) == (120_000, 121_080)


def test_7_a_packet_that_waits_has_no_timer() -> None:
    assert sender([lost(1000)]).due_ns() is None


def test_7_the_maximum() -> None:
    """A maximum of 3: the third timeout repeats the packet, the fourth is fatal."""
    s = sender([SentPacket(1000, timeouts=2)])
    s.on_timer(101_000)
    assert (code(s.packets[0]), s.failed, s.choice()) == ((1, 1000, 0, 3, 0), False, (0, False))
    s = sender([SentPacket(1000, timeouts=3)])
    s.on_timer(101_000)
    assert (code(s.packets[0]), s.failed) == ((0, 1000, 0, 3, 0), True)
    assert s.due_ns() is None


# 8. Windows and PLB at a reply (pp. 84-86, 90-97)


def test_8_a_packet_counts_once() -> None:
    """By its bit in the first EACK, and not when the base passes it. `8 + 1/8`, then `+ 1/8.125`."""
    s = reply(sender([fly(1000), fly(1080), fly(1160)]), 0, 1080, eack=2)
    packets = [(0, 1000, 0, 0, 0), (3, 1080, 0, 0, 0), (0, 1160, 0, 0, 0)]
    assert view(s) == (0, packets, 532_480)
    assert view(reply(s, 2, 1160)) == (2, [(0, 1160, 0, 0, 0)], 540_545)


def test_8_a_reply_behind_the_base() -> None:
    s = sender([fly(1000), fly(1080)])
    s.base = 5
    packets = [(0, 1000, 0, 0, 0), (0, 1080, 0, 0, 0)]
    assert view(reply(s, 4, 1080, eack=2)) == (5, packets, 524_288)
    # It ends a period of inactivity all the same.
    assert s.last_activity_ns == 11_080


def test_8_the_nack_for_a_full_buffer() -> None:
    """`ncwnd` falls from 16 to 8, at most once per RTT. `fcwnd` grows as at any ACK. Packet 1 stays
    in flight."""
    s = reply(sender([fly(1000), fly(1080), fly(1160)]), 1, 1080, nack=True)
    assert view(s) == (1, [(0, 1080, 0, 0, 0), (0, 1160, 0, 0, 0)], 532_480)
    assert s.cc.ncwnd_q16 == 524_288
    assert reply(s, 1, 1160, nack=True).cc.ncwnd_q16 == 524_288


def test_8_plb_with_one_congested_round() -> None:
    """The window is 2 packets, the delay 20000 ns against a target of 10000. An ACK of 2 packets
    moves the flow. The NACK with the same numbers does not."""
    for nack, moves in ((False, 1), (True, 0)):
        plb = PLB(attempt_threshold=1)
        s = sender([fly(1000), fly(1080), fly(1160)], 131_072, 1_048_576, plb=plb)
        reply(s, 2, 1080, nack=nack, rtt=20_000)
        assert (plb.moves, s.cc.fcwnd_q16) == (moves, 78_644)


def test_8_the_next_packet_has_the_new_label() -> None:
    labels = FlowLabels(42, spray_flow_key(42, 7, 0, 5))
    assert [labels.after(moves) for moves in (0, 1)] == [643_263, 884_988]


# 10. What is refused


def test_10_replies_and_frames_that_no_run_makes() -> None:
    with pytest.raises(ValueError, match="never left"):
        reply(sender([fly(1000)]), 2, 1000)
    with pytest.raises(ValueError, match="never left"):
        reply(sender([fly(1000)]), 0, 1000, eack=2)
    with pytest.raises(ValueError, match="no packet"):
        sender([fly(0)], ONE, ONE).on_frame(80)


@pytest.mark.parametrize(
    "options",
    [
        {"initial_fcwnd": 0.001},
        {"initial_fcwnd": 65},
        {"initial_ncwnd": 0.5},
        {"initial_ncwnd": 65},
        {"recovery": "rack"},
        {"ooo_threshold": 128},
        {"rack_rtt_factor": 0},
        {"tlp_rtt_factor": 65_536},
        {"min_tlp_ns": 0},
        {"tx_window": 0},
        {"tx_window": 1025},
        {"ack_request_cwnd": 65},
        {"ack_request_log2": 16},
        {"max_timeouts": 0},
        {"max_early_retransmissions": 1 << 32},
    ],
)
def test_10_settings_out_of_range(options: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=next(iter(options))):
        config(**options)


# More cases of the same rules


def test_the_first_timeout_has_no_smoothed_rtt() -> None:
    """Before the first measurement the guard of the cut is the timeout, 100000 ns after time 0."""
    cc = config()
    cc.on_repeat(99_999, 1)
    assert (cc.fcwnd_q16, cc.rto_ns, cc.gap) == (8 * ONE, 100_000, 0)
    cc.on_repeat(100_000, 1)
    assert (cc.fcwnd_q16, cc.fabric_marker_ns) == (4 * ONE, 100_000)


def test_rack_comes_before_the_timeout_and_both_before_the_probe() -> None:
    """Everything is due at 101000. Packet 0 is an early retransmission, packet 1 a timeout, and
    there is no probe, since packet 0 already waits."""
    s = sender([fly(1000), fly(1000)], cc=rack())
    s.packets[0].rack_due_ns = 101_000
    s.last_activity_ns, s.tlp_pto_ns = 81_000, 20_000
    s.on_timer(101_000)
    assert [code(p) for p in s.packets] == [(1, 1000, 0, 0, 1), (1, 1000, 0, 1, 0)]
    assert s.probed


def test_a_shorter_timeout_can_be_due_at_once() -> None:
    """The time lies in the past. RACK repeats packet 0, which sets the timeout back from 200000 to
    100000 ns."""
    s = sender([fly(1000), fly(2000)], cc=rack())
    s.cc.rto_ns = 200_000
    s.packets[0].rack_due_ns = 150_000
    s.last_activity_ns, s.tlp_pto_ns = 149_000, 20_000
    s.on_timer(150_000)
    assert [p.place for p in s.packets] == [Place.WAITING, Place.IN_FLIGHT]
    assert s.due_ns() == 102_000


def test_the_smallest_ncwnd_is_one_packet() -> None:
    cc = config(initial_ncwnd=1)
    cc.on_reply(10_000, rtt_ns=10_000, delay_ns=5_000, packets=0, rx_level=0, nack=True)
    assert (cc.ncwnd_q16, cc.gap) == (ONE, 0)


def test_the_window_of_the_sender_limits_new_packets_only() -> None:
    packets = [fly(0), fly(80), lost(160)]
    assert sender(packets, cc=config(tx_window=3)).choice() == (2, False)
    packets[2].place = Place.IN_FLIGHT
    assert sender(packets, cc=config(tx_window=3)).choice() is None


def test_an_eack_that_was_faster_than_the_average_does_not_cut_the_window() -> None:
    """The reply sets the marker to one of its own round trips ago, 9999 ns. The guard of the cut is
    the smoothed one, (3 * 10000 + 9999) / 4 = 9999.75, rounded down. With 9996 it is 9999."""
    for rtt, cut in ((10_000, True), (9_999, True), (9_996, False)):
        s = sender([fly(1000), fly(1080), fly(1160), fly(1240)], cc=config(ema_alpha=0.25))
        reply(s, 0, 1240, eack=8, rtt=rtt)
        assert s.packets[0].place is Place.WAITING
        assert s.cc.fcwnd_q16 == (266_240 if cut else 532_480)
