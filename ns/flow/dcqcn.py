"""DCQCN reaction point, Zhu et al., SIGCOMM 2015, §3.1.

This follows Days' Mellanox model of Li et al. (SIGCOMM 2019).
Periodic checks replace immediate cuts and byte-triggered increases.
The first decrease check has a 1 ns offset. Ties run in feedback, alpha,
increase, decrease order. Rates and alpha use floating point. The caller
supplies congestion notifications and owns packet pacing.
"""

import math


def _ticks_through(start: float, period: float, through: float) -> int:
    """Count firings using the same absolute deadlines as the timer loop."""
    # Subtracting a large start time can round a due tick just below an
    # integer. Check the nearest deadline before deciding which side it is on.
    tick = round((through - start) / period)
    return tick - 1 if start + tick * period > through else tick


class DCQCN:
    """One flow's current rate, target rate and congestion estimate.

    Pass rates in bits/s (min_rate <= rate <= max_rate), a gain in [0, 1]
    and nondecreasing times in seconds. Deliver all CNPs
    or ECN echoes with ``on_feedback(now)`` before calling ``advance(now)``
    to read the sending rate at that timestamp.
    """

    def __init__(
        self,
        max_rate: float,
        *,
        rate: float | None = None,
        min_rate: float = 100e6,
        g: float = 1 / 256,
        ai_rate: float = 50e6,
        hai_rate: float = 100e6,
        alpha_resume_interval: float = 1e-6,
        rate_decrease_interval: float = 4e-6,
        rp_timer: float = 900e-6,
        fast_recovery_times: int = 1,
        clamp_target_rate: bool = False,
    ) -> None:
        if rate is None:
            rate = max_rate
        for interval in (alpha_resume_interval, rate_decrease_interval, rp_timer):
            if not 0 < interval < math.inf:
                raise ValueError("DCQCN timer intervals must be positive and finite")

        self.max_rate = max_rate
        self.min_rate = min_rate
        self.g = g
        self.ai_rate = ai_rate
        self.hai_rate = hai_rate
        self.alpha_resume_interval = alpha_resume_interval
        self.rate_decrease_interval = rate_decrease_interval
        self.rp_timer = rp_timer
        self.fast_recovery_times = fast_recovery_times
        self.clamp_target_rate = clamp_target_rate

        self.rate = self.target_rate = rate
        self.alpha = 1.0
        self._now = 0.0
        self._start = self._last_cut = 0.0
        self._next_alpha = self._next_increase = self._next_decrease = math.inf
        self._alpha_ticks = self._increase_ticks = 0
        self._alpha_pending = False

    @property
    def stage(self) -> int:
        """The increase stage stays at hyper-increase until the next cut."""
        return min(self._increase_ticks, self.fast_recovery_times + 1)

    def on_feedback(self, now: float) -> None:
        """Apply strictly earlier timers, then record the mark."""
        self.advance(now, inclusive=False)
        if self._next_alpha == math.inf:
            # The first notification arms both checks but only requests a cut.
            self._start = now
            self._next_alpha = now + self.alpha_resume_interval
            self._next_decrease = now + 1e-9 + self.rate_decrease_interval
            return
        self._alpha_pending = True
        if self._next_decrease == math.inf:
            # Skip idle checks, keeping the original grid even after a long gap.
            origin = self._start + 1e-9
            period = self.rate_decrease_interval
            ticks = _ticks_through(origin, period, now - 4 * math.ulp(now))
            self._next_decrease = origin + (ticks + 1) * period

    def advance(self, now: float, *, inclusive: bool = True) -> None:
        """Fire timers through now. Use inclusive=False for a completing ACK."""
        if not math.isfinite(now) or now < self._now:
            raise ValueError("DCQCN time must be finite and nondecreasing")
        self._now = now
        # Allow a few ulps for equivalent sums of floating-point seconds.
        slack = 4 * math.ulp(now)
        limit = now + slack if inclusive else now - slack
        # Only a cut needs the intermediate alpha. Between cuts alpha
        # decays geometrically after the first tick.
        while (due := min(self._next_increase, self._next_decrease)) <= limit:
            through = min(limit, due + 4 * math.ulp(due))
            if self._next_decrease <= through and self._next_alpha <= through:
                self._update_alpha(through)
            if self._next_increase <= through:
                self._increase()
            if self._next_decrease <= through:
                self._decrease()
        if self._next_alpha <= limit:
            self._update_alpha(limit)

    def _update_alpha(self, through: float) -> None:
        # Count from the first mark to avoid accumulating clock drift.
        ticks = _ticks_through(self._start, self.alpha_resume_interval, through)
        count = ticks - self._alpha_ticks
        # Only the first of these updates can see a new mark.
        decay = 1 - self.g
        self.alpha = decay * self.alpha + self.g * self._alpha_pending
        self.alpha *= decay ** (count - 1)
        self._alpha_pending = False
        self._alpha_ticks = ticks
        self._next_alpha = self._start + (ticks + 1) * self.alpha_resume_interval

    def _increase(self) -> None:
        # Fast recovery holds the target fixed, followed by AI, then HAI.
        first_ai = self.fast_recovery_times
        if self.stage >= first_ai:
            step = self.ai_rate if self.stage == first_ai else self.hai_rate
            self.target_rate = min(self.max_rate, self.target_rate + step)
        self.rate = (self.rate + self.target_rate) / 2
        self._increase_ticks += 1
        self._next_increase = self._last_cut + (self._increase_ticks + 1) * self.rp_timer

    def _decrease(self) -> None:
        if self.clamp_target_rate or self.stage > 0:
            self.target_rate = self.rate
        self.rate = max(self.min_rate, self.rate * (1 - self.alpha / 2))
        self._increase_ticks = 0
        self._last_cut = self._next_decrease
        self._next_decrease = math.inf
        self._next_increase = self._last_cut + self.rp_timer
