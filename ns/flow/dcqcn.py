"""DCQCN reaction point, Zhu et al., SIGCOMM 2015, §3.1.

Days follows the Mellanox model of Li et al. (SIGCOMM 2019). Periodic checks
replace immediate cuts and byte-triggered increases. The first decrease check
has a 1 ns offset. Feedback precedes tied alpha, increase and decrease timers.
Alpha uses Q63 and each half of a rate average rounds down separately.
"""

from fractions import Fraction

DCQCN_ALPHA_ONE = 1 << 63
type Firings = tuple[int, int, int]  # alpha ticks, increases, cuts


class DCQCN:
    """One flow's rate in bits/s, with whole nanosecond times and intervals.

    Deliver all marks with ``on_feedback(now_ns)``, then call ``advance(now_ns)``
    before reading the state at that time. Use positive integer timer intervals.
    Pass a decimal string for ``g`` to preserve every digit of a long gain.
    Set ``min_rate`` on links below 100 Mbit/s, or marks cannot slow the flow.
    The methods return the counts of alpha ticks, rate increases and cuts.
    """

    def __init__(
        self,
        max_rate: float,
        *,
        rate: float | None = None,
        min_rate: int = 100_000_000,
        g: float | str = 1 / 256,
        ai_rate: int = 50_000_000,
        hai_rate: int = 100_000_000,
        alpha_resume_interval_ns: int = 1000,
        rate_decrease_interval_ns: int = 4000,
        rp_timer_ns: int = 900_000,
        fast_recovery_times: int = 1,
        clamp_target_rate: bool = False,
    ) -> None:
        if rate is None:
            rate = max_rate
        rates = (max_rate, rate, min_rate, ai_rate, hai_rate)
        if any(not r.is_integer() or r < 0 for r in rates):
            raise ValueError("DCQCN rates must be nonnegative whole bits/s.")
        if min(min_rate, rate) < 3:
            raise ValueError("DCQCN needs a minimum rate of at least 3 bit/s.")
        if rate > max_rate:
            raise ValueError("The initial DCQCN rate exceeds max_rate.")
        intervals = (alpha_resume_interval_ns, rate_decrease_interval_ns, rp_timer_ns)
        if any(type(t) is not int or t <= 0 for t in intervals):
            raise ValueError("DCQCN intervals must be positive integers (nanoseconds).")
        if fast_recovery_times < 0:
            raise ValueError("fast_recovery_times must be nonnegative.")
        self.max_rate = int(max_rate)
        self.rate = self.target_rate = int(rate)
        self.min_rate = min(int(min_rate), self.rate)
        # Round the decimal gain to nearest, ties to even, once at setup.
        gain = Fraction(str(g))
        if not 0 <= gain <= 1:
            raise ValueError("DCQCN gain g must be between 0 and 1.")
        self.g_q63 = round(gain * DCQCN_ALPHA_ONE)
        self.ai_rate = int(ai_rate)
        self.hai_rate = int(hai_rate)
        self.alpha_resume_interval_ns = alpha_resume_interval_ns
        self.rate_decrease_interval_ns = rate_decrease_interval_ns
        self.rp_timer_ns = rp_timer_ns
        self.fast_recovery_times = fast_recovery_times
        self.clamp_target_rate = clamp_target_rate

        self.alpha_q63 = DCQCN_ALPHA_ONE
        self.stage = 0
        self.next_alpha_ns = self.next_increase_ns = self.next_decrease_ns = 0
        self.armed = self.increase_armed = False
        self.alpha_pending = self.decrease_pending = False

    @property
    def alpha(self) -> float:
        """Congestion estimate as a fraction."""
        return self.alpha_q63 / DCQCN_ALPHA_ONE

    @property
    def rate_floor(self) -> int:
        """Lower bound after averaging two rates with separately floored halves."""
        return 2 * ((self.min_rate - 1) // 2)

    def on_feedback(self, now_ns: int) -> Firings:
        """Apply strictly earlier timers, then record one CNP or ECN echo."""
        if not self.armed:
            # The first mark requests a cut but does not count in the EWMA.
            self.armed = self.decrease_pending = True
            self.next_alpha_ns = now_ns + self.alpha_resume_interval_ns
            self.next_decrease_ns = now_ns + self.rate_decrease_interval_ns + 1
            return 0, 0, 0
        counts = self.advance(now_ns, inclusive=False)
        self.alpha_pending = self.decrease_pending = True
        return counts

    def advance(self, now_ns: int, *, inclusive: bool = True) -> Firings:
        """Settle all timers through ``now_ns``. A completing ACK excludes ties."""
        if not self.armed:
            return 0, 0, 0
        bound = now_ns + int(inclusive)
        ticks, increases, cuts = self.materialize(bound)
        ticks += self._alpha_through(bound - 1)
        # Skip idle checks without moving the original decrease grid.
        if self.next_decrease_ns < bound:
            period = self.rate_decrease_interval_ns
            elapsed = bound - self.next_decrease_ns
            self.next_decrease_ns += (elapsed + period - 1) // period * period
        return ticks, increases, cuts

    def materialize(self, bound_ns: int) -> Firings:
        """Apply rate changes strictly before bound_ns, as on a Days pacing tick.

        A tick at t uses bound t + 1. Leave alpha ticks that no cut reads
        pending until the next mark, cut or full state sample.
        """
        ticks = increases = cuts = 0
        while True:
            inc = self.next_increase_ns if self.increase_armed else bound_ns
            dec = self.next_decrease_ns if self.decrease_pending else bound_ns
            if min(inc, dec) >= bound_ns:
                return ticks, increases, cuts
            if dec <= inc:
                ticks += self._alpha_through(dec)
            if inc <= dec:
                self._increase()
                increases += 1
            if dec <= inc:
                self._decrease()
                cuts += 1

    def _alpha_through(self, now_ns: int) -> int:
        if now_ns < self.next_alpha_ns:
            return 0
        ticks = (now_ns - self.next_alpha_ns) // self.alpha_resume_interval_ns + 1
        self.next_alpha_ns += ticks * self.alpha_resume_interval_ns
        # Only the first tick can see a mark. Floor each decay individually.
        keep = DCQCN_ALPHA_ONE - self.g_q63
        self.alpha_q63 = keep * self.alpha_q63 // DCQCN_ALPHA_ONE
        if self.alpha_pending:
            self.alpha_q63 += self.g_q63
            self.alpha_pending = False
        for _ in range(ticks - 1):
            if not self.alpha_q63 or not self.g_q63:
                break
            self.alpha_q63 = keep * self.alpha_q63 // DCQCN_ALPHA_ONE
        return ticks

    def _increase(self) -> None:
        # Fast recovery holds the target fixed, followed by AI, then HAI.
        first_ai = self.fast_recovery_times
        if self.stage >= first_ai:
            step = self.ai_rate if self.stage == first_ai else self.hai_rate
            self.target_rate = min(self.max_rate, self.target_rate + step)
        self.rate = self.rate // 2 + self.target_rate // 2
        self.stage = min(self.stage + 1, first_ai + 1)
        self.next_increase_ns += self.rp_timer_ns

    def _decrease(self) -> None:
        if self.clamp_target_rate or self.stage:
            self.target_rate = self.rate
        # Round the reduction R * alpha / 2 up to a whole bit/s.
        divisor = 2 * DCQCN_ALPHA_ONE
        reduction = (self.rate * self.alpha_q63 + divisor - 1) // divisor
        self.rate = max(self.min_rate, self.rate - reduction)
        self.stage = 0
        self.decrease_pending = False
        self.increase_armed = True
        self.next_increase_ns = self.next_decrease_ns + self.rp_timer_ns
        self.next_decrease_ns += self.rate_decrease_interval_ns
