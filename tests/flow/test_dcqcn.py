"""Mellanox DCQCN rates and an independent, event-by-event timer trace."""

import json
from collections import Counter
from heapq import heapify, heappop, heappush
from pathlib import Path
from random import Random

import pytest

from ns.flow.dcqcn import DCQCN

GBPS = 1_000_000_000
ONE = 1 << 63


def test_mark_cannot_raise_rate_on_a_ten_megabit_link() -> None:
    cc = DCQCN(max_rate=10_000_000)
    cc.on_feedback(now_ns=0)
    cc.advance(now_ns=4001)
    assert cc.rate == cc.min_rate == 10_000_000


def test_whole_rates_in_scientific_notation_match_integer_rates() -> None:
    for cc in (DCQCN(10**10), DCQCN(10e9), DCQCN(10e9, rate=10e9)):
        # A marked 1000-byte packet arrives every 800 ns at 10 Gb/s.
        for t in range(0, 4001, 800):
            cc.on_feedback(t)
        cc.advance(4001)
        assert (cc.alpha_q63, cc.rate, cc.target_rate, cc.stage) == (
            ONE,
            5_000_000_000,
            10**10,
            0,
        )
        assert isinstance(cc.rate, int) and isinstance(cc.target_rate, int)


def test_first_feedback_starts_decay_and_delays_the_first_cut() -> None:
    cc = DCQCN(max_rate=10 * GBPS)
    cc.advance(1_000_000)
    assert (cc.alpha, cc.rate, cc.target_rate) == (1, 10 * GBPS, 10 * GBPS)
    cc.on_feedback(1_000_000)
    cc.advance(1_004_000)
    assert cc.alpha_q63 == ONE * 255**4 // 256**4
    assert cc.rate == 10 * GBPS
    cc.advance(1_004_001)
    assert cc.rate == 5_077_668_427


def test_feedback_precedes_alpha_then_increase_then_decrease() -> None:
    cc = DCQCN(
        max_rate=8 * GBPS,
        g=0.5,
        alpha_resume_interval_ns=1,
        rate_decrease_interval_ns=3,
        rp_timer_ns=3,
    )
    cc.on_feedback(0)
    cc.advance(4)
    assert (cc.alpha, cc.rate) == (1 / 16, 7_750_000_000)
    # Two more decays, then feedback at 7 ns. Increase toward 8 Gbps
    # before saving the new target and applying the second cut.
    cc.on_feedback(7)
    assert (cc.alpha, cc.rate) == (1 / 64, 7_750_000_000)
    cc.on_feedback(7)
    assert cc.advance(7) == (1, 1, 1)
    assert cc.alpha == 65 / 128
    assert cc.target_rate == 7_875_000_000
    assert cc.rate == 7_875_000_000 * (256 - 65) // 256
    cc.advance(8)
    assert cc.alpha == 65 / 256


def test_last_ack_can_stop_before_a_tied_cut() -> None:
    cc = DCQCN(10 * GBPS, g=0)
    cc.on_feedback(0)
    cc.advance(4001, inclusive=False)
    assert cc.rate == 10 * GBPS
    cc.advance(4001)
    assert cc.rate == 5 * GBPS


def test_second_immediate_mark_and_no_fast_recovery_steps() -> None:
    cc = DCQCN(
        max_rate=10 * GBPS,
        rate=6 * GBPS,
        g=1,
        fast_recovery_times=0,
        alpha_resume_interval_ns=5000,
        rate_decrease_interval_ns=4999,
    )
    cc.on_feedback(0)
    cc.on_feedback(0)
    cc.advance(5000)
    assert (cc.alpha, cc.rate) == (1, 3 * GBPS)
    cc.advance(905000)
    assert (cc.alpha, cc.target_rate, cc.rate) == (0, 6_050_000_000, 4_525_000_000)


def test_fast_recovery_additive_and_hyper_increase_reach_steady_rate() -> None:
    cc = DCQCN(
        max_rate=10 * GBPS,
        rate=6 * GBPS,
        g=0,
        ai_rate=GBPS,
        hai_rate=2 * GBPS,
        rp_timer_ns=10_000,
    )
    cc.on_feedback(0)
    expected = [
        (6 * GBPS, 3_000_000_000),
        (6 * GBPS, 4_500_000_000),
        (7 * GBPS, 5_750_000_000),
        (9 * GBPS, 7_375_000_000),
        (10 * GBPS, 8_687_500_000),
    ]
    for i, state in enumerate(expected):
        cc.advance(4001 + i * 10_000)
        assert (cc.target_rate, cc.rate) == state
        assert cc.stage == min(i, 2)
    cc.advance(1_000_000)
    # Each half is truncated separately. Days settles one bit/s below line rate.
    assert (cc.target_rate, cc.rate, cc.stage) == (cc.max_rate, cc.max_rate - 1, 2)


@pytest.mark.parametrize("clamp, target", [(False, 8 * GBPS), (True, 4 * GBPS)])
def test_repeated_cuts_restart_increase_and_respect_the_floor(
    clamp: bool,
    target: int,
) -> None:
    cc = DCQCN(
        max_rate=8 * GBPS,
        min_rate=3 * GBPS,
        g=0,
        rp_timer_ns=20000,
        clamp_target_rate=clamp,
    )
    cc.on_feedback(0)
    cc.on_feedback(5000)
    assert cc.rate == 4 * GBPS
    cc.advance(24001)  # the first cut's increase was cancelled
    assert (cc.rate, cc.target_rate) == (3 * GBPS, target)
    cc.advance(28001)
    assert cc.rate == (3 * GBPS + target) // 2


def test_more_feedback_in_one_decrease_period_never_raises_rate() -> None:
    rates = []
    for count in range(5):
        cc = DCQCN(max_rate=10 * GBPS, g=0.25)
        cc.on_feedback(0)
        for t in range(1, count + 1):
            cc.on_feedback(t * 1000)
        cc.advance(4001)
        rates.append(cc.rate)
    assert rates == sorted(rates, reverse=True)
    assert rates[0] > rates[-1] == 5 * GBPS


def test_days_trace_keeps_lazy_alpha_and_rounds_each_half_separately() -> None:
    # Days fa99eb3, DcqcnController with a decimal gain and odd rates.
    cc = DCQCN(
        10_000_000_001,
        rate=6_000_000_003,
        min_rate=100_000_001,
        ai_rate=50_000_001,
        hai_rate=100_000_003,
        g=0.1,
        alpha_resume_interval_ns=3,
        rate_decrease_interval_ns=5,
        rp_timer_ns=5,
    )
    assert cc.g_q63 == 922337203685477581
    cc.on_feedback(2)
    assert cc.materialize(9) == (2, 0, 1)
    assert (cc.alpha_q63, cc.rate) == (7470931349852368404, 3_570_000_001)
    cc.on_feedback(12)
    cc.on_feedback(13)
    assert cc.advance(13) == (0, 1, 1)
    assert (cc.alpha_q63, cc.rate) == (6723838214867131563, 3_040_867_500)
    # A tick reads the rate. The next mark consumes the six deferred alpha ticks.
    assert cc.materialize(31) == (0, 3, 0)
    assert cc.next_alpha_ns == 14
    assert (cc.rate, cc.target_rate) == (4_654_483_440, 4_935_000_005)
    assert cc.on_feedback(32) == (6, 0, 0)
    assert cc.alpha_q63 == 4117954200151440919
    assert cc.advance(33) == (1, 1, 1)
    assert cc.advance(51) == (6, 3, 0)
    assert (cc.alpha_q63, cc.rate) == (2459772534138227611, 4_780_291_688)
    assert (cc.next_alpha_ns, cc.next_decrease_ns, cc.next_increase_ns) == (53, 53, 53)


def _reference(
    marks: list[int],
    samples: list[int],
    periods: tuple[int, int, int],
    clamp: bool,
) -> dict[int, tuple[int, int, int, int]]:
    """Schedule each timer separately, with exact integer nanosecond ties."""
    feedback, update, increase, decrease, sample = range(5)
    a, d, r = periods
    stop = samples[-1]
    events = [(t, feedback) for t in marks] + [(t, sample) for t in samples]
    events.extend((t, update) for t in range(marks[0] + a, stop + 1, a))
    events.extend((t, decrease) for t in range(marks[0] + d + 1, stop + 1, d))
    heapify(events)

    alpha = ONE
    rate = target = 6 * GBPS
    stage = received = 0
    last_update = 1  # the first mark triggers only the decrease check
    last_check = 0
    next_increase = None
    trace = {}
    while events:
        t, event = heappop(events)
        if t > stop:
            break
        if event == feedback:
            received += 1
        elif event == update:
            alpha = (7 * alpha + ONE * (received > last_update)) // 8
            last_update = received
        elif event == increase and t == next_increase:
            step = (0, 50_000_000, 100_000_000)[min(stage, 2)]
            target = min(10 * GBPS, target + step)
            rate = target // 2 + rate // 2
            stage = min(2, stage + 1)
            next_increase = t + r
            heappush(events, (next_increase, increase))
        elif event == decrease and received > last_check:
            if clamp or stage:
                target = rate
            rate = max(100_000_000, rate * (2 * ONE - alpha) // (2 * ONE))
            stage = 0
            last_check = received
            next_increase = t + r
            heappush(events, (next_increase, increase))
        elif event == sample:
            trace[t] = alpha, rate, target, stage
    return trace


@pytest.mark.parametrize("periods", [(2, 7, 11), (4, 7, 7), (13, 5, 17)])
@pytest.mark.parametrize("clamp", [False, True])
def test_lazy_updates_match_scheduled_timers_on_seeded_feedback(
    periods: tuple[int, int, int],
    clamp: bool,
) -> None:
    rng = Random(8257)
    marks = sorted(rng.randrange(3000) for _ in range(150))
    counts = Counter(marks)
    samples = sorted(set(marks).union(range(0, 4001, 100)))
    expected = _reference(marks, samples, periods, clamp)
    a, d, r = periods
    cc = DCQCN(
        max_rate=10 * GBPS,
        rate=6 * GBPS,
        g=1 / 8,
        clamp_target_rate=clamp,
        alpha_resume_interval_ns=a,
        rate_decrease_interval_ns=d,
        rp_timer_ns=r,
    )
    for t, state in expected.items():
        for _ in range(counts[t]):
            cc.on_feedback(t)
        cc.advance(t)
        actual = cc.alpha_q63, cc.rate, cc.target_rate, cc.stage
        assert actual == state


def test_days_scalar_dcqcn_feedback_ticks_and_freeze() -> None:
    path = Path(__file__).parents[1] / "reference/days/dcqcn.json"
    rows = json.loads(path.read_text())["observed"]["dcqcn"]
    cc = DCQCN(
        8 * GBPS,
        min_rate=GBPS,
        g=0.25,
        ai_rate=125_000_000,
        hai_rate=500_000_000,
        alpha_resume_interval_ns=2000,
        rate_decrease_interval_ns=2000,
        rp_timer_ns=2000,
    )
    for row in rows:
        if row["kind"] == "feedback":
            counts = cc.on_feedback(row["time_ns"])
        elif row["frozen"]:
            counts = cc.advance(row["time_ns"])
        else:
            counts = cc.materialize(row["bound_ns"])
        assert counts == (
            row["alpha_ticks"],
            row["increase_fires"],
            row["decrease_cuts"],
        )
        assert cc.alpha_q63 == row["after_alpha_q63"]
        assert cc.rate == row["after_current_rate_bps"]
        assert cc.target_rate == row["after_target_rate_bps"]
        assert cc.stage == row["after_stage"]
