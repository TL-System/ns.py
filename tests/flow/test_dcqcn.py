"""Mellanox DCQCN rates and an independent, event-by-event timer trace."""

from collections import Counter
from heapq import heapify, heappop, heappush
from random import Random

import pytest

from ns.flow.dcqcn import DCQCN


def test_first_feedback_starts_decay_and_delays_the_first_cut() -> None:
    cc = DCQCN(max_rate=10e9)
    cc.advance(1)
    assert (cc.alpha, cc.rate, cc.target_rate) == (1, 10e9, 10e9)
    cc.on_feedback(1)
    cc.advance(1 + 4e-6)
    assert (cc.alpha, cc.rate) == ((255 / 256) ** 4, 10e9)
    cc.advance(1 + 4.001e-6)
    assert cc.rate == 10e9 * (1 - (255 / 256) ** 4 / 2)


def test_feedback_precedes_alpha_then_increase_then_decrease() -> None:
    cc = DCQCN(
        max_rate=8e9, g=0.5, alpha_resume_interval=1e-9,
        rate_decrease_interval=3e-9, rp_timer=3e-9,
    )
    cc.on_feedback(0)
    cc.advance(4e-9)
    assert (cc.alpha, cc.rate) == (1 / 16, 7.75e9)
    # Two more decays, then feedback at 7 ns. Increase toward 8 Gbps
    # before saving the new target and applying the second cut.
    cc.on_feedback(7e-9)
    assert (cc.alpha, cc.rate) == (1 / 64, 7.75e9)
    cc.on_feedback(7e-9)  # all simultaneous marks precede both checks
    cc.advance(7e-9)
    assert cc.alpha == 65 / 128
    assert cc.target_rate == 7.875e9
    assert cc.rate == 7.875e9 * (1 - 65 / 256)
    cc.advance(8e-9)
    assert cc.alpha == 65 / 256


def test_last_ack_can_stop_before_a_tied_cut() -> None:
    cc = DCQCN(10e9, g=0)
    cc.on_feedback(0)
    cc.advance(4.001e-6, inclusive=False)
    assert cc.rate == 10e9
    cc.advance(4.001e-6)
    assert cc.rate == 5e9


def test_second_immediate_mark_and_no_fast_recovery_steps() -> None:
    cc = DCQCN(
        max_rate=10e9, rate=6e9, g=1, fast_recovery_times=0,
        alpha_resume_interval=5e-6, rate_decrease_interval=4.999e-6,
    )
    cc.on_feedback(0)
    cc.on_feedback(0)
    cc.advance(5e-6)
    assert (cc.alpha, cc.rate) == (1, 3e9)
    cc.advance(905e-6)
    assert (cc.alpha, cc.target_rate, cc.rate) == (0, 6.05e9, 4.525e9)


@pytest.mark.parametrize("gain", [1 / 256, 1])
def test_periodic_marks_with_a_nonzero_clock_origin(gain: float) -> None:
    cc = DCQCN(max_rate=10e9, g=gain)
    now = 1.0
    for _ in range(13):
        cc.on_feedback(now)
        now += 500e-9
    # Every 1 µs alpha period contains a mark. Only one cut is due by 6 µs.
    assert cc.alpha == 1
    assert cc.rate == 5e9


def test_fast_recovery_additive_and_hyper_increase_reach_line_rate() -> None:
    cc = DCQCN(
        max_rate=10e9, rate=6e9, g=0, ai_rate=1e9, hai_rate=2e9, rp_timer=10e-6,
    )
    cc.on_feedback(0)
    for i, (target, rate) in enumerate(
        [(6, 3), (6, 4.5), (7, 5.75), (9, 7.375), (10, 8.6875)]
    ):
        cc.advance(4.001e-6 + i * 10e-6)
        assert (cc.target_rate, cc.rate) == (target * 1e9, rate * 1e9)
        assert cc.stage == min(i, 2)
    cc.advance(0.001)
    assert (cc.rate, cc.stage) == (cc.max_rate, 2)


@pytest.mark.parametrize("clamp, target", [(False, 8e9), (True, 4e9)])
def test_repeated_cuts_restart_increase_and_respect_the_floor(
    clamp: bool, target: float,
) -> None:
    cc = DCQCN(
        max_rate=8e9, min_rate=3e9, g=0, rp_timer=20e-6, clamp_target_rate=clamp,
    )
    cc.on_feedback(0)
    cc.on_feedback(5e-6)
    assert cc.rate == 4e9
    cc.advance(24.001e-6)  # the first cut's increase was cancelled
    assert (cc.rate, cc.target_rate) == (3e9, target)
    cc.advance(28.001e-6)
    assert cc.rate == (3e9 + target) / 2


def test_more_feedback_in_one_decrease_period_never_raises_rate() -> None:
    rates = []
    for count in range(5):
        cc = DCQCN(max_rate=10e9, g=0.25)
        cc.on_feedback(0)
        for t in range(1, count + 1):
            cc.on_feedback(t * 1e-6)
        cc.advance(4.001e-6)
        rates.append(cc.rate)
    assert rates == sorted(rates, reverse=True)
    assert rates[0] > rates[-1] == 5e9


def _reference(
    marks: list[int], samples: list[int], periods: tuple[int, int, int], clamp: bool,
) -> dict[int, tuple[float, float, float, int]]:
    """Schedule each timer separately, with exact integer nanosecond ties."""
    feedback, update, increase, decrease, sample = range(5)
    a, d, r = periods
    stop = samples[-1]
    events = [(t, feedback) for t in marks] + [(t, sample) for t in samples]
    events.extend((t, update) for t in range(marks[0] + a, stop + 1, a))
    events.extend((t, decrease) for t in range(marks[0] + d + 1, stop + 1, d))
    heapify(events)

    alpha = 1.0
    rate = target = 6e9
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
            alpha = (7 * alpha + (received > last_update)) / 8
            last_update = received
        elif event == increase and t == next_increase:
            step = (0, 50e6, 100e6)[min(stage, 2)]
            target = min(10e9, target + step)
            rate = (target + rate) / 2
            stage = min(2, stage + 1)
            next_increase = t + r
            heappush(events, (next_increase, increase))
        elif event == decrease and received > last_check:
            if clamp or stage:
                target = rate
            rate = max(100e6, rate * (1 - alpha / 2))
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
    periods: tuple[int, int, int], clamp: bool,
) -> None:
    rng = Random(8257)
    marks = sorted(rng.randrange(3000) for _ in range(150))
    counts = Counter(marks)
    samples = sorted(set(marks).union(range(0, 4001, 100)))
    expected = _reference(marks, samples, periods, clamp)
    a, d, r = periods
    cc = DCQCN(
        max_rate=10e9, rate=6e9, g=1 / 8, clamp_target_rate=clamp,
        alpha_resume_interval=a * 1e-9, rate_decrease_interval=d * 1e-9,
        rp_timer=r * 1e-9,
    )
    for t, state in expected.items():
        for _ in range(counts[t]):
            cc.on_feedback(t * 1e-9)
        cc.advance(t * 1e-9)
        actual = cc.alpha, cc.rate, cc.target_rate, cc.stage
        assert actual == pytest.approx(state, rel=1e-13, abs=1e-14)


def test_rejects_nonpositive_timer_and_backwards_time() -> None:
    with pytest.raises(ValueError, match="interval"):
        DCQCN(10e9, alpha_resume_interval=0)
    cc = DCQCN(10e9)
    cc.on_feedback(0.01)
    with pytest.raises(ValueError, match="time"):
        cc.advance(0)
