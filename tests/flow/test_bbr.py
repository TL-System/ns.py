"""The rules of BBR version 3, checked with the worked cases of its specification.

A segment has 1,000 bytes and times are in nanoseconds. Each case was computed by hand from the text of
draft-ietf-ccwg-bbr-07. The sections and the names are those of the specification.
"""

from collections.abc import Mapping

import pytest

from ns.flow.bbr import (
    BBR,
    GAINS,
    INF,
    TICKS,
    BBRSender,
    RateSample,
    SentPacket,
    State,
    inflight_at_loss,
    is_inflight_too_high,
    window_max,
)
from ns.flow.sack import Range, Segment, is_lost

MS = 1_000_000
SECOND = 10**9


# 1. Rounding


def divide_up(a: int, b: int) -> int:
    return -(-a // b)


@pytest.mark.parametrize("rtt", [1, 3, 7 * MS, 27_700_000, 999_999_937, SECOND])
@pytest.mark.parametrize("volume", [1, 999, 3_000, 1_000_003])
def test_bdp_exact(volume: int, rtt: int) -> None:
    """What arrives in one round trip gives a rate, and the rate gives the same volume again."""
    s = sender({"bw": volume * SECOND // rtt, "min_rtt_ns": rtt}, 0, 0)
    assert s.bdp == volume


def test_bdp_rounds_up() -> None:
    """3,000 bytes in 7 ms are 428,571.4 bytes per second. Rounded down, the BDP would be 2,999."""
    assert 3_000 * SECOND // (7 * MS) == 428_571
    assert 428_571 * 7 * MS // SECOND == 2_999
    assert sender({"bw": 428_571, "min_rtt_ns": 7 * MS}, 0, 0).bdp == 3_000


@pytest.mark.parametrize(
    ("lost", "tx_in_flight", "too_high"),
    [
        (2_000, 100_000, False),
        (2_001, 100_000, True),
        (0, 0, False),
        # One lost segment is above 2% as long as less than 50 were in flight.
        (1_000, 50_000, False),
        (1_000, 49_999, True),
    ],
)
def test_is_inflight_too_high(lost: int, tx_in_flight: int, too_high: bool) -> None:
    assert is_inflight_too_high(lost, tx_in_flight) is too_high


@pytest.mark.parametrize(
    ("tx_in_flight", "lost", "volume"),
    [
        # 99,000 + (1,980 - 2,000) / 0.98 = 98,979.6: the prefix can be negative.
        (100_000, 3_000, 98_979),
        # 9,000 + 180 / 0.98 = 9,183.7: the first loss.
        (10_000, 1_000, 9_183),
        # More was lost before than was in flight before.
        (2_000, 5_000, 0),
    ],
)
def test_inflight_at_loss(tx_in_flight: int, lost: int, volume: int) -> None:
    assert inflight_at_loss(tx_in_flight, lost, 1_000) == volume


# 2. The start, and pacing. A round trip of 27.7 ms is known, so the first rate is 1,000,000 bytes per
# second, which is 1 ms for each packet.


def begin(
    total: int, mss: int = 1_000, rtt: float | None = None
) -> tuple[BBRSender, list[Segment]]:
    s = BBRSender(total, BBR(mss=mss, initial_rtt=rtt, seed=7, key=42))
    return s, s.begin(0)


def start(total: int = 11_000) -> BBRSender:
    return begin(total, rtt=0.0277)[0]


@pytest.mark.parametrize(
    ("mss", "window"), [(1_000, 10_000), (1_460, 14_600), (4_096, 14_600), (9_000, 18_000)]
)
def test_initial_window(mss: int, window: int) -> None:
    assert begin(1, mss)[0].cwnd == window


def test_first_pacing_rate() -> None:
    """2.77 times 10,000 bytes, in 27.7 ms or in the 1 ms that is taken if nothing is known."""
    assert start().pacing_rate == 1_000_000
    assert begin(11_000)[0].pacing_rate == 27_700_000


def test_second_packet_with_and_without_a_known_round_trip() -> None:
    assert begin(100_000, 4_096)[0].departure_ns == 101_281
    assert begin(100_000, 4_096, 10e-6)[0].departure_ns == 1_013


def test_one_packet_each_millisecond() -> None:
    s, first = begin(11_000, rtt=0.0277)
    assert first == [(0, 1_000, False)]
    assert s.departure_ns == MS

    # A tick at any other time does nothing.
    sent = [s.on_tick(now) for now in (MS - 1, MS, MS, 2 * MS)]
    assert sent == [[], [(1_000, 1_000, False)], [], [(2_000, 1_000, False)]]


def test_pacing_keeps_the_fraction() -> None:
    """At 3,000,000 bytes per second a packet takes 333,333.33 ns."""
    s = start()
    s.pacing_rate, s.next_send_ticks = 3_000_000, 0
    due = []
    for _ in range(3):
        s._pace(1_000, s._due_ns)
        due.append((s.next_send_ticks, s._due_ns))
    step = 341_333_334
    assert due == [(step, 333_334), (2 * step, 666_667), (3 * step, 1_000_001)]


def test_a_late_packet_starts_a_new_interval() -> None:
    s = start()
    s.pacing_rate, s.next_send_ticks = 3_000_000, 0
    s._pace(1_000, 500)
    assert s.next_send_ticks == 500 * TICKS + 341_333_334


def test_two_packets_never_leave_in_the_same_nanosecond() -> None:
    s = start()
    s.pacing_rate, s.next_send_ticks = 10**15, 0
    s._pace(1_000, 0)
    assert s._due_ns == 1


def test_a_new_rate_does_not_move_the_packet_that_waits() -> None:
    s = start()
    s.pacing_rate = 500_000_000
    assert s.departure_ns == MS


# 3. One lost packet. Packet k leaves at k ms up to packet 9, when the window is full. Each ACK comes
# 30 ms after its packet. Packet 2 is lost.


def ack(s: BBRSender, edge: int, blocks: list[Range], echo: int, now: int) -> list[Segment]:
    return s.on_ack(edge, blocks, now, now - echo)


def full() -> BBRSender:
    s = start()
    for k in range(1, 10):
        s.on_tick(k * MS)
    return s


def ack0() -> BBRSender:
    s = full()
    ack(s, 1_000, [], 0, 30 * MS)
    return s


def ack1() -> BBRSender:
    s = ack0()
    ack(s, 2_000, [], MS, 31 * MS)
    return s


def ack4() -> BBRSender:
    s = ack1()
    ack(s, 2_000, [(3_000, 4_000)], 3 * MS, 33 * MS)
    ack(s, 2_000, [(3_000, 5_000)], 4 * MS, 34 * MS)
    return s


def ack5() -> BBRSender:
    s = ack4()
    assert ack(s, 2_000, [(3_000, 6_000)], 5 * MS, 35 * MS) == [(2_000, 1_000, True)]
    return s


def ack10() -> BBRSender:
    s = ack5()
    for k in (6, 7, 8, 9):
        assert not ack(s, 2_000, [(3_000, 1_000 * k + 1_000)], k * MS, (30 + k) * MS)
    assert not ack(s, 2_000, [(3_000, 11_000)], 30 * MS, 60 * MS)
    # The timeout of RFC 6298 is 1 s here.
    s.rto_ns = SECOND
    return s


def test_full() -> None:
    s = full()
    assert (s.inflight, s.cwnd, s.departure_ns, s.timer_ns) == (10_000, 10_000, None, SECOND)
    assert (s.cwnd_limited, s.is_cwnd_limited) == (10_000, True)


def test_ack0() -> None:
    """1,000 bytes in 30 ms. The window grows, because less than the initial window was delivered."""
    s = ack0()
    assert (s.max_bw, s.bw, s.round_count, s.round_start) == (33_333, 33_333, 1, True)
    assert s.next_round_delivered == 1_000
    assert (s.extra_acked, s.full_bw, s.pacing_rate, s.cwnd) == (1_000, 33_333, 1_000_000, 11_000)
    assert (s.min_rtt_ns, s.connection_min_rtt_ns) == (27_700_000, 27_700_000)

    # Packet 10 left at once. Its interval starts at this ACK, and at the send time of packet 0.
    assert list(s.packets.values())[-1] == SentPacket(
        start=10_000,
        stop=11_000,
        send_ns=30 * MS,
        first_send_ns=0,
        delivered_ns=30 * MS,
        delivered=1_000,
        lost=0,
        tx_in_flight=10_000,
        app_limited=False,
    )


def test_ack1() -> None:
    """Every byte was sent and the window has room: the flow has too little to send."""
    s = ack1()
    assert (s.max_bw, s.app_limited, s.round_start, s.cwnd) == (64_516, 11_000, False, 12_000)


def test_ack4() -> None:
    """2,000 bytes above packet 2 are not enough to take it for lost."""
    s = ack4()
    assert (s.max_bw, s.lost, s.mode, s.cwnd, s.inflight) == (117_647, 0, "ordinary", 14_000, 7_000)


def test_ack5() -> None:
    """Packet 2 is lost and leaves again at once. The window goes on growing."""
    s = ack5()
    assert (s.lost, s.inflight, s.mode) == (1_000, 6_000, "recovery")
    assert s.control.recovery_point == 11_000
    assert (s.is_loss_in_round, s.loss_events_in_round, s.loss_round_delivered) == (True, 1, 5_000)
    assert (s.prior_cwnd, s.cwnd) == (14_000, 15_000)
    assert next(iter(s.packets.values())) == SentPacket(
        start=2_000,
        stop=3_000,
        send_ns=35 * MS,
        first_send_ns=5 * MS,
        delivered_ns=35 * MS,
        delivered=5_000,
        lost=1_000,
        tx_in_flight=6_000,
        app_limited=True,
        again=True,
    )


def test_ack10() -> None:
    """Packet 2 is not marked again, though the scoreboard still calls it lost."""
    s = ack10()
    assert (s.lost, s.inflight) == (1_000, 1_000)
    assert (s.max_bw, s.round_count, s.next_round_delivered) == (300_000, 2, 10_000)


def test_done() -> None:
    """The packet that was sent again arrives: the recovery and the loss round end."""
    s = ack10()
    ack(s, 11_000, [], 35 * MS, 65 * MS)
    assert (s.mode, s.delivered, s.inflight, s.packets) == ("ordinary", 11_000, 0, {})
    assert s.timer_ns is None
    assert (s.loss_round_start, s.is_loss_in_round, s.max_bw) == (True, False, 300_000)
    assert (s.bw_shortterm, s.state) == (INF, "startup")


# 4. The packet that was sent again is lost too. Only the timer finds it.


def expired() -> BBRSender:
    s = ack10()
    assert s.timer_ns == 1_035 * MS
    assert s.on_timeout(1_034 * MS) == []
    assert s.on_timeout(1_035 * MS) == [(2_000, 1_000, True)]
    return s


def test_expired() -> None:
    """Nothing else is in flight: the flow restarts from idle, so the clocks restart."""
    s = expired()
    assert (s.lost, s.inflight, s.cwnd, s.mode) == (2_000, 1_000, 1_000, "after_timeout")
    assert s.timer_ns == 3_035 * MS
    assert (s.idle_restart, s.first_send_ns, s.delivered_ns) == (True, 1_035 * MS, 1_035 * MS)


def test_the_window_comes_back_after_the_timeout() -> None:
    """The restart kept the 10,000 bytes counted before, so extra_acked is 11,000 - 9,000."""
    assert ack10().cwnd == 20_000
    s = expired()
    ack(s, 11_000, [], 1_035 * MS, 1_065 * MS)
    assert (s.mode, s.delivered, s.bdp, s.extra_acked) == ("ordinary", 11_000, 8_310, 2_000)
    assert (s.cwnd, s.idle_restart) == (20_000, False)


# 5. A timeout while the first packets still arrive


def late() -> BBRSender:
    s = full()
    s.on_timeout(SECOND)
    return s


def test_late() -> None:
    s = late()
    assert (s.lost, s.inflight, s.cwnd) == (10_000, 1_000, 1_000)
    assert (s.loss_events_in_round, s.prior_cwnd) == (10, 10_000)


def test_late0() -> None:
    """The ACK of the first transmission would give 1,000 bytes in 5 ms, too short to be true."""
    s = late()
    assert ack(s, 1_000, [], 0, 1_005 * MS) == [(1_000, 1_000, True)]
    assert (s.max_bw, s.delivered, s.cwnd, s.inflight) == (0, 1_000, 4_000, 1_000)

    # Only packets that count as in flight leave C.inflight.
    ack(s, 3_000, [], 2 * MS, 1_005 * MS + 1)
    assert (s.delivered, s.inflight, s.lost) == (3_000, 0, 10_000)


# 6. When a recovery starts


@pytest.mark.parametrize(
    ("ranges", "lost"),
    [
        ([(1_000, 3_001)], True),
        ([(1_000, 3_000), (4_000, 4_001)], True),
        ([(1_000, 2_000), (3_000, 4_000), (5_000, 5_001)], True),
        ([(1_000, 3_000)], False),
        ([(1_000, 2_000), (3_000, 4_000)], False),
    ],
)
def test_three_packets_above_make_a_loss(ranges: list[Range], lost: bool) -> None:
    assert is_lost(1_000, ranges, 0) is lost


# 7. The steps of the model. min_rtt is 10 ms and bw 10,000,000 bytes per second: a BDP of 100,000.

MODEL = {
    "state": "cruise",
    "max_bw": 10_000_000,
    "_bw_filter": [0, 10_000_000],
    "bw": 10_000_000,
    "min_rtt_ns": 10 * MS,
    "full_bw_reached": True,
    "bw_probe_wait_ns": 2_500 * MS,
}


def sender(changes: Mapping[str, object], inflight: int, cwnd: int) -> BBRSender:
    """The sender of this section, with some attributes changed."""
    s = start(SECOND)
    connection = {
        "connection_min_rtt_ns": 10 * MS,
        "pacing_rate": 9_900_000,
        "send_quantum": 9_900,
        "inflight": inflight,
        "cwnd": cwnd,
    }
    for name, value in {**MODEL, **connection, **changes}.items():
        assert hasattr(s, name)
        setattr(s, name, value)
    s._bw_filter = list(s._bw_filter)
    return s


def base(**changes: object) -> BBRSender:
    return sender(changes, 100_000, 200_000)


def test_volumes() -> None:
    s = base()
    assert (s.bdp, s._one_bdp(s.bw), s.target_inflight) == (100_000, 100_000, 100_000)
    assert s.bdp_multiple(10_000_000, 200) == 200_000
    assert base(state="up").quantization_budget(225_000) == 227_000

    # The offload budget of three quanta decides on a short path.
    assert base(send_quantum=65_536).quantization_budget(100_000) == 196_608
    short = base(bw=5_000_000_000, min_rtt_ns=10_000, send_quantum=65_536)
    assert (short.bdp, short._one_bdp(5_000_000_000)) == (50_000, 196_608)
    assert base(send_quantum=2_000).quantization_budget(0) == 6_000


@pytest.mark.parametrize(
    ("rate", "quantum"),
    [
        (9_900_000, 9_900),
        (65_536_000, 65_536),
        (65_537_000, 65_536),
        (1_999_999, 2_000),
        (100, 2_000),
    ],
)
def test_send_quantum(rate: int, quantum: int) -> None:
    s = base(pacing_rate=rate)
    s._set_send_quantum()
    assert s.send_quantum == quantum


@pytest.mark.parametrize(
    ("state", "rate"),
    [
        ("cruise", 9_900_000),
        ("down", 8_910_000),
        ("up", 12_375_000),
        ("drain", 4_950_000),
        ("startup", 27_423_000),
    ],
)
def test_pacing_rate(state: State, rate: int) -> None:
    s = base()
    s._set_pacing_rate(GAINS[state].pacing)
    assert s.pacing_rate == rate


def test_the_rate_never_goes_down_before_the_pipe_was_full() -> None:
    s = base(full_bw_reached=False)
    s._set_pacing_rate(50)
    assert s.pacing_rate == 9_900_000


# Is the pipe full?


def rate(value: int, limited: bool = False) -> RateSample:
    return RateSample(has_data=True, delivery_rate=value, app_limited=limited)


def growing(full_bw: int, count: int, **changes: object) -> BBRSender:
    values = {
        "state": "startup",
        "full_bw_reached": False,
        "round_start": True,
        "full_bw": full_bw,
        "full_bw_count": count,
    }
    return base(**(values | changes))


@pytest.mark.parametrize(
    ("full_bw", "count", "sample", "after"),
    [
        # Exactly 25% more is growth.
        (1_000_000, 2, 1_250_000, (1_250_000, 0, False)),
        (1_000_000, 1, 1_249_999, (1_000_000, 2, False)),
        # Rounding can turn a tie into "no growth": 1,000 and 1,250 bytes in 3 ms.
        (333_333, 0, 416_666, (333_333, 1, False)),
    ],
)
def test_growth(full_bw: int, count: int, sample: int, after: tuple[int, int, bool]) -> None:
    s = growing(full_bw, count)
    s._check_full_bw_reached(rate(sample))
    assert (s.full_bw, s.full_bw_count, s.full_bw_reached) == after


def test_the_third_round_without_growth_starts_drain() -> None:
    s = growing(1_000_000, 2)
    s._check_full_bw_reached(rate(1_249_999))
    s._check_startup_done(rate(1_249_999))
    assert (s.full_bw_now, s.full_bw_reached, s.state) == (True, True, "drain")


def test_samples_that_do_not_count_for_a_full_pipe() -> None:
    limited, within = growing(1_000_000, 2), growing(1_000_000, 2, round_start=False)
    limited._check_full_bw_reached(rate(1, True))
    within._check_full_bw_reached(rate(1))
    assert (limited.full_bw_count, within.full_bw_count) == (2, 2)


def lossy(events: int, lost: int) -> BBRSender:
    s = growing(0, 0, loss_round_start=True, loss_events_in_round=events, inflight_latest=120_000)
    s.control.in_recovery = True
    s._check_startup_done(RateSample(has_data=True, lost=lost, tx_in_flight=200_000))
    return s


def test_loss_ends_startup() -> None:
    """Six losses and more than 2% in a round: the limit is what the last round delivered."""
    s = lossy(6, 6_000)
    assert (s.state, s.full_bw_reached, s.inflight_longterm) == ("drain", True, 120_000)
    assert [lossy(5, 6_000).state, lossy(6, 4_000).state] == ["startup", "startup"]


# Drain and ProbeBW


@pytest.mark.parametrize(
    ("inflight", "round_count", "state"),
    [(100_000, 5, "down"), (100_001, 5, "drain"), (100_001, 8, "drain"), (100_001, 9, "down")],
)
def test_draining(inflight: int, round_count: int, state: State) -> None:
    changes = {"state": "drain", "drain_start_round": 5, "round_count": round_count}
    s = sender(changes, inflight, 200_000)
    s._check_drain_done(50 * MS)
    assert s.state == state


def test_down_begins() -> None:
    s = base()
    s._start_down(50 * MS)
    assert (s.state, s.cycle_stamp_ns, s.is_bw_probe_stopping) == ("down", 50 * MS, True)
    assert (s._picks, s.probe_up_acked_per_inc) == (1, INF)


def test_random_waits() -> None:
    """0 or 1 rounds and 2 s to 3 s, and each draw is another one."""
    s = base()
    draws = []
    for _ in range(8):
        s._pick_probe_wait()
        draws.append((s.rounds_since_probe_up, s.bw_probe_wait_ns))
    assert {rounds for rounds, _ in draws} == {0, 1}
    assert all(2 * SECOND <= wait < 3 * SECOND for _, wait in draws)
    assert len({wait for _, wait in draws}) == 8


@pytest.mark.parametrize(
    ("limit", "inflight", "ends"),
    [
        (100_000, 85_000, True),
        (100_000, 85_001, False),
        (200_000, 100_000, True),
        (200_000, 100_001, False),
    ],
)
def test_down_ends(limit: int, inflight: int, ends: bool) -> None:
    s = sender({"inflight_longterm": limit}, inflight, 200_000)
    assert s._is_time_to_cruise() is ends


@pytest.mark.parametrize(("limit", "left"), [(6_000, 5_000), (5_000, 4_000), (4_500, 4_000)])
def test_headroom(limit: int, left: int) -> None:
    assert sender({"inflight_longterm": limit}, 0, 0).inflight_with_headroom == left


@pytest.mark.parametrize(
    ("rounds", "now", "cwnd", "probes"),
    [
        (0, 2_500 * MS, 200_000, False),
        (0, 2_500 * MS + 1, 200_000, True),
        (62, 0, 200_000, False),
        (63, 0, 200_000, True),
        # The target has 20.5 segments, which is 21 rounds.
        (20, 0, 20_500, False),
        (21, 0, 20_500, True),
    ],
)
def test_time_to_probe(rounds: int, now: int, cwnd: int, probes: bool) -> None:
    assert sender({"rounds_since_probe_up": rounds}, 0, cwnd)._is_time_to_probe_bw(now) is probes


def acked(tx_in_flight: int, value: int = 10_000_000) -> RateSample:
    return RateSample(
        has_data=True,
        newly_acked=1_000,
        delivery_rate=value,
        tx_in_flight=tx_in_flight,
        delivered=100_000,
    )


def test_refill_forgets_the_short_term_model() -> None:
    changes = {"rounds_since_probe_up": 63, "bw_shortterm": 9, "inflight_shortterm": 9}
    s = sender(changes, 0, 200_000)
    s._update_probe_bw_cycle_phase(acked(100_000), 0, 0)
    assert (s.state, s.bw_shortterm, s.inflight_shortterm) == ("refill", INF, INF)


def test_up_begins_one_round_later() -> None:
    s = sender({"state": "refill", "round_start": True}, 100_000, 200_000)
    s._update_probe_bw_cycle_phase(acked(100_000, 9_000_000), 100_000, 0)
    assert (s.state, s.check_probe_loss, s.full_bw) == ("up", True, 9_000_000)
    assert (s.probe_up_acked_per_inc, s.bw_probe_up_rounds) == (200_000, 1)


@pytest.mark.parametrize(
    ("rounds", "step"), [(1, 100_000), (2, 50_000), (7, 1_562), (8, 1_000), (30, 1_000)]
)
def test_the_slope_doubles(rounds: int, step: int) -> None:
    s = base(bw_probe_up_rounds=rounds)
    s._raise_slope()
    assert (s.probe_up_acked_per_inc, s.bw_probe_up_rounds) == (step, min(rounds + 1, 30))


UP = {
    "state": "up",
    "inflight_longterm": 150_000,
    "bw_probe_up_acked": 1_500,
    "probe_up_acked_per_inc": 1_000,
    "full_bw": 1,
}


def test_climbing() -> None:
    """1,500 + 1,000 bytes make two steps, if the window was full."""
    s = sender(UP | {"cwnd_limited": 150_000}, 149_000, 150_000)
    s._update_probe_bw_cycle_phase(acked(150_000), 150_000, 0)
    assert (s.state, s.inflight_longterm, s.bw_probe_up_acked) == ("up", 152_000, 500)

    s = sender(UP | {"delivered": 1}, 149_000, 150_000)
    s._update_probe_bw_cycle_phase(acked(150_000), 150_000, 0)
    assert s.inflight_longterm == 150_000


def test_the_limit_follows_what_was_in_flight() -> None:
    s = sender({"inflight_longterm": 90_000}, 0, 90_000)
    s._update_probe_bw_cycle_phase(acked(95_000), 0, 0)
    assert s.inflight_longterm == 95_000


def test_up_ends_when_the_pipe_is_full() -> None:
    s = sender({"state": "up", "full_bw_now": True}, 150_000, 200_000)
    s._update_probe_bw_cycle_phase(acked(150_000), 150_000, 0)
    assert (s.state, s.prev_probe_too_high, s.prev_probe_precautionary) == ("down", False, False)


def test_careful() -> None:
    """After a probe with too much loss, UP ends as soon as one more segment would pass the limit."""

    def careful(found: int) -> BBRSender:
        changes = {
            "prev_probe_too_high": True,
            "inflight_longterm": 150_500,
            "probe_up_acked_per_inc": 150_500,
        }
        s = sender(UP | changes, found - 1_000, 150_500)
        s._update_probe_bw_cycle_phase(acked(100_000), found, 0)
        return s

    s = careful(150_000)
    assert (s.state, s.prev_probe_too_high, s.prev_probe_precautionary) == ("down", False, True)
    assert careful(149_000).state == "up"


def test_after_the_last_ack_of_a_probe() -> None:
    """A careful probe without loss is followed by another. Otherwise the filter moves on."""
    changes = {"state": "down", "is_bw_probe_stopping": True, "round_start": True}
    s = sender(changes | {"prev_probe_precautionary": True}, 100_000, 150_000)
    s._update_probe_bw_cycle_phase(acked(100_000), 100_000, 0)
    assert s.state == "refill"

    s = sender(changes, 100_000, 150_000)
    s._update_probe_bw_cycle_phase(acked(100_000), 100_000, 0)
    assert (s.state, s._bw_filter, s.max_bw) == ("cruise", [10_000_000, 0], 10_000_000)


# Loss


def victim(tx_in_flight: int = 100_000, app_limited: bool = False) -> SentPacket:
    return SentPacket(0, 1_000, 0, 0, 0, 0, 0, tx_in_flight, app_limited)


def probing(lost_before: int, *victims: SentPacket) -> BBRSender:
    changes = {"state": "up", "check_probe_loss": True, "lost": lost_before}
    s = sender(changes, 100_000, 200_000)
    for p in victims:
        s._handle_lost_packet(p, 0)
    return s


def test_a_loss_while_up_probes() -> None:
    """97,999 / 0.98 = 99,998.98 bytes were in flight when the loss passed 2%."""
    s = probing(1_001, victim())
    assert (s.state, s.inflight_longterm) == ("down", 99_998)
    assert (s.prev_probe_too_high, s.check_probe_loss) == (True, False)

    # Exactly 2% is not too much.
    s = probing(1_000, victim())
    assert (s.state, s.inflight_longterm, s.check_probe_loss) == ("up", INF, True)

    # The second loss of the same probe does not count.
    s = probing(1_001, victim(), victim())
    assert (s.inflight_longterm, s._picks, s.is_loss_in_round) == (99_998, 1, True)


def test_losses_of_one_ack_count_in_ascending_order() -> None:
    """The first packet sets the limit: 99,998. The second one alone would give 89,794."""
    s = probing(1_001)
    s._mark_lost([victim(), victim(90_000)], 0)
    assert s.inflight_longterm == 99_998


def test_the_limit_after_a_loss_is_at_least_70_percent_of_the_target() -> None:
    assert probing(1_001, victim(20_000)).inflight_longterm == 70_000


def test_a_loss_with_too_little_to_send_ends_up_only() -> None:
    s = probing(1_001, victim(app_limited=True))
    assert (s.state, s.inflight_longterm) == ("down", INF)


@pytest.mark.parametrize(
    ("bw_latest", "inflight_latest", "bounds"),
    [(9_500_000, 95_000, (9_500_000, 140_000)), (5_000_000, 150_000, (7_000_000, 150_000))],
)
def test_a_loss_in_cruise(bw_latest: int, inflight_latest: int, bounds: tuple[int, int]) -> None:
    changes = {"is_loss_in_round": True, "bw_latest": bw_latest, "inflight_latest": inflight_latest}
    s = sender(changes, 0, 200_000)
    s._adapt_lower_bounds()
    assert (s.bw_shortterm, s.inflight_shortterm) == bounds


def test_no_bounds_while_probing_or_without_a_loss() -> None:
    for s in (base(state="refill", is_loss_in_round=True), base()):
        s._adapt_lower_bounds()
        assert s.bw_shortterm == INF


# Filters


@pytest.mark.parametrize(
    ("previous", "current", "max_bw", "sample", "after"),
    [
        # A larger sample counts even if the flow had too little to send. A smaller one does not.
        (5, 7, 7, rate(9, True), (9, 9)),
        (5, 7, 7, rate(6, True), (7, 7)),
        (5, 0, 7, rate(3), (3, 5)),
        (0, 0, 7, rate(3), (3, 3)),
    ],
)
def test_max_bw(
    previous: int, current: int, max_bw: int, sample: RateSample, after: tuple[int, int]
) -> None:
    s = sender({"_bw_filter": [previous, current], "max_bw": max_bw}, 0, 0)
    s._update_max_bw(sample)
    assert (s._bw_filter[1], s.max_bw) == after


@pytest.mark.parametrize(
    ("samples", "now", "length", "after"),
    [
        ([(10, 3), (1, 9)], 10, 10, [(10, 5), (1, 9)]),
        ([(10, 3), (1, 9)], 11, 10, [(11, 5), (10, 3)]),
        ([(10, 3), (9, 9)], 11, 1, [(11, 5)]),
    ],
)
def test_window_max(samples: list[Range], now: int, length: int, after: list[Range]) -> None:
    assert window_max(samples, now, 5, length) == after


@pytest.mark.parametrize(
    ("delivered", "after"),
    [
        # 100,000 bytes are expected in 10 ms. No more has arrived: a new interval begins.
        (100_000, (10 * MS, 1_000, 1_000)),
        (100_001, (0, 101_001, 1_001)),
    ],
)
def test_aggregation(delivered: int, after: tuple[int, int, int]) -> None:
    s = sender({"extra_acked_delivered": delivered}, 0, 200_000)
    s._update_ack_aggregation(acked(100_000), 10 * MS)
    assert (s.extra_acked_start_ns, s.extra_acked_delivered, s.extra_acked) == after


# The window


@pytest.mark.parametrize(
    ("before", "full_bw_reached", "after"),
    [
        # After the pipe was full, the window is cut at once.
        (150_000, True, 151_000),
        (199_500, True, 200_000),
        (250_000, True, 200_000),
        # Before, it grows below the maximum, and is not cut.
        (199_999, False, 200_999),
        (200_000, False, 200_000),
        (250_000, False, 250_000),
    ],
)
def test_window(before: int, full_bw_reached: bool, after: int) -> None:
    changes: dict[str, object] = {"delivered": 1_000_000, "full_bw_reached": full_bw_reached}
    if not full_bw_reached:
        changes["state"] = "startup"
    s = sender(changes, 0, before)
    s._set_cwnd(acked(0))
    assert s.cwnd == after


@pytest.mark.parametrize(
    ("state", "window"), [("down", 100_000), ("cruise", 85_000), ("drain", 180_000)]
)
def test_volume_caps(state: State, window: int) -> None:
    changes = {"state": state, "inflight_longterm": 100_000, "inflight_shortterm": 180_000}
    s = sender(changes, 0, 200_000)
    s._set_cwnd(acked(0))
    assert s.cwnd == window


# ProbeRTT and restart from idle


def aged(rtt: int, now: int) -> BBRSender:
    s = base(cycle_stamp_ns=9_000 * MS)
    rs = acked(100_000)
    rs.rtt_ns = rtt
    s.update_on_ack(rs, 100_000, now)
    return s


def test_min_rtt_expires_after_more_than_ten_seconds() -> None:
    assert aged(10 * MS, 10_000 * MS).state == "cruise"

    # An equal sample does not renew the minimum. A smaller one does.
    assert aged(10 * MS, 5).min_rtt_stamp_ns == 0
    assert aged(10 * MS - 1, 5).min_rtt_stamp_ns == 5


def test_probe_rtt() -> None:
    """The window is half of the smaller BDP, and more is in flight: the 200 ms have not started."""
    s = aged(12 * MS, 10_000 * MS + 1)
    assert (s.state, s.min_rtt_ns, s.probe_rtt_cwnd) == ("probe_rtt", 12 * MS, 50_000)
    assert (s.cwnd, s.prior_cwnd, s.probe_rtt_done_ns) == (50_000, 200_000, None)


def held(done: int | None, round_start: bool, now: int) -> BBRSender:
    changes: dict[str, object] = {
        "state": "probe_rtt",
        "probe_rtt_cwnd": 50_000,
        "prior_cwnd": 200_000,
        "probe_rtt_done_ns": done,
        "round_start": round_start,
    }
    s = sender(changes, 50_000, 50_000)
    s._handle_probe_rtt(now)
    return s


def test_held() -> None:
    """ProbeRTT ends after more than 200 ms and a round. The window comes back."""
    assert held(None, False, 7).probe_rtt_done_ns == 200 * MS + 7
    after = [held(100, True, 100), held(100, False, 101), held(100, True, 101)]
    assert [(s.state, s.cwnd, s.min_rtt_stamp_ns) for s in after] == [
        ("probe_rtt", 50_000, 0),
        ("probe_rtt", 50_000, 0),
        ("cruise", 200_000, 101),
    ]


def idle(app_limited: int = 1_000, inflight: int = 0) -> BBRSender:
    changes = {"state": "down", "app_limited": app_limited, "pacing_rate": 8_910_000}
    s = sender(changes, inflight, 200_000)
    s._handle_restart_from_idle(100 * MS)
    return s


def test_restart_from_idle() -> None:
    s = idle()
    assert (s.idle_restart, s.pacing_rate, s.cwnd) == (True, 9_900_000, 200_000)
    assert s.extra_acked_start_ns == 100 * MS
    s._pace(1_000, 100 * MS)
    assert s._due_ns == 100_101_011

    # The minimum round trip can expire without a ProbeRTT now.
    s.min_rtt_expired = True
    s._check_probe_rtt(RateSample(), 0)
    assert s.state == "down"

    assert not idle(app_limited=0).idle_restart
    assert not idle(inflight=1_000).idle_restart


# 8. Segments are whole packets


def test_tail() -> None:
    """The rescue segment of RFC 6675 would be bytes 10,300 to 11,299. The last packet goes."""
    s = start(11_300)
    s.control.in_recovery, s.control.recovery_point = True, 11_300
    s.una, s.nxt, s.sacked = 3_000, 11_300, [(4_000, 5_000)]
    s.high_rxt, s.rescue_rxt = 11_300, 2_000
    segment, _ = s._peek()
    assert segment == (11_000, 300, True)


# The settings


@pytest.mark.parametrize("mss", [0, -1, True, 1.5])
def test_bad_segment_size(mss: int) -> None:
    with pytest.raises(ValueError, match="mss"):
        BBR(mss=mss)


def test_bad_initial_round_trip() -> None:
    with pytest.raises(ValueError, match="initial_rtt"):
        BBR(initial_rtt=0.0)
