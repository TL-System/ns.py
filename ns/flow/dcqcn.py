"""DCQCN reaction point, Zhu et al., SIGCOMM 2015, §3.1.

DCQCN is congestion control for data center networks that carry RDMA (direct memory access over the
network). It controls a sending rate, not a window. A switch with a filling queue marks packets
(ECN, explicit congestion notification), the receiver reports the marks back, and the sender's
network card, the "reaction point", slows down. Such a report is called "feedback" here: a
congestion notification packet (CNP), or an acknowledgment that echoes a mark.

The sender keeps three numbers. `rate` (the current rate, in bits/s) is what it sends at.
`target_rate` (bits/s) is what it climbs back toward. `alpha`, between 0 and 1, estimates how
persistent congestion is.

* Alpha: every `alpha_resume_interval_ns`, alpha moves a fraction `g` of the way toward 1 if
  feedback arrived in that interval, and toward 0 if not.
* Cut: every `rate_decrease_interval_ns`, if feedback arrived since the last check, the rate drops
  by the fraction alpha / 2. The target is usually set to the rate before the cut.
* Increase: `rp_timer_ns` after a cut, and every `rp_timer_ns` after that, the rate moves halfway to
  the target. The first such steps leave the target alone ("fast recovery"). The next one first
  raises the target by `ai_rate` ("additive increase"), and all later ones by `hai_rate` ("hyper
  increase"), until another cut starts over.

Only a timer drives the increases; there is no counter of bytes sent.

Days, a simulator written in Rust, follows the Mellanox model of Li et al. (SIGCOMM 2019). Periodic
checks replace immediate cuts and byte-triggered increases. The first decrease check has a 1 ns
offset. Feedback precedes tied alpha, increase and decrease timers: a mark at the very nanosecond of
a timer is seen by that timer.

No event is scheduled for any of these timers. The controller only remembers when each is next due,
and the caller asks it to catch up before reading the rate.

Rates are whole bits/s and alpha is a whole number too, in "Q63" form: the integer `alpha_q63`
stands for alpha_q63 / 2^63. So every run computes the same values. Each half of a rate average
rounds down separately.
"""

from fractions import Fraction

# The integer that stands for alpha = 1.
DCQCN_ALPHA_ONE = 1 << 63
type Firings = tuple[int, int, int]  # alpha ticks, increases, cuts


class DCQCN:
    """One flow's rate in bits/s, with whole nanosecond times and intervals.

    Deliver all marks with ``on_feedback(now_ns)``, then call ``advance(now_ns)``
    before reading the state at that time. Use positive integer timer intervals.
    Pass a decimal string for ``g`` to preserve every digit of a long gain.
    Set ``min_rate`` on links below 100 Mbit/s, or marks cannot slow the flow.
    The methods return the counts of alpha ticks, rate increases and cuts.

    Parameters
    ----------
    max_rate: float
        the highest rate in bits/s, normally that of the link. A whole number.
    rate: float or None
        initial rate in bits/s. Defaults to None, which is max_rate. At least 3.
    min_rate: int
        lowest rate in bits/s that a cut can reach, at least 3. Defaults to 100 Mbit/s. An
        initial rate below it takes its place.
    g: float or str
        gain of the alpha average, from 0 to 1. Defaults to 1/256.
    ai_rate: int
        additive increase of the target in bits/s. Defaults to 50 Mbit/s.
    hai_rate: int
        hyper increase of the target in bits/s. Defaults to 100 Mbit/s.
    alpha_resume_interval_ns: int
        time between alpha updates in ns. Defaults to 1000.
    rate_decrease_interval_ns: int
        time between checks for a cut in ns. Defaults to 4000.
    rp_timer_ns: int
        time between rate increases in ns. Defaults to 900,000.
    fast_recovery_times: int
        how many increases after a cut leave the target alone. Defaults to 1.
    clamp_target_rate: bool
        whether every cut sets the target to the rate before it. If False, a cut that comes
        before any increase since the last cut keeps the old target. Defaults to False.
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

        # Rates are kept as integers, so fractions of a bit/s are refused rather than rounded.
        rates = (max_rate, rate, min_rate, ai_rate, hai_rate)
        if any(not r.is_integer() or r < 0 for r in rates):
            raise ValueError("DCQCN rates must be nonnegative whole bits/s.")

        # Below 3 bit/s the floor of `rate_floor` could be zero, and sending would stop.
        if min(min_rate, rate) < 3:
            raise ValueError("DCQCN needs a minimum rate of at least 3 bit/s.")
        if rate > max_rate:
            raise ValueError("The initial DCQCN rate exceeds max_rate.")
        intervals = (alpha_resume_interval_ns, rate_decrease_interval_ns, rp_timer_ns)
        if any(type(t) is not int or t <= 0 for t in intervals):
            raise ValueError("DCQCN intervals must be positive integers (nanoseconds).")
        if fast_recovery_times < 0:
            raise ValueError("fast_recovery_times must be nonnegative.")

        # The rates in bits/s. The flow starts at `rate`, with that as its target.
        self.max_rate = int(max_rate)
        self.rate = self.target_rate = int(rate)
        self.min_rate = min(int(min_rate), self.rate)

        # Round the decimal gain to nearest, ties to even, once at setup.
        gain = Fraction(str(g))
        if not 0 <= gain <= 1:
            raise ValueError("DCQCN gain g must be between 0 and 1.")
        self.g_q63 = round(gain * DCQCN_ALPHA_ONE)

        # The increase steps in bits/s.
        self.ai_rate = int(ai_rate)
        self.hai_rate = int(hai_rate)

        # The periods of the three timers in ns, and the two rules of the reaction.
        self.alpha_resume_interval_ns = alpha_resume_interval_ns
        self.rate_decrease_interval_ns = rate_decrease_interval_ns
        self.rp_timer_ns = rp_timer_ns
        self.fast_recovery_times = fast_recovery_times
        self.clamp_target_rate = clamp_target_rate

        # Alpha starts at 1, so that the first cut is a deep one unless alpha has had time to
        # decay. `stage` counts the increases since the last cut, up to fast_recovery_times + 1.
        self.alpha_q63 = DCQCN_ALPHA_ONE
        self.stage = 0

        # When each timer is next due, in ns. Meaningless until the timer runs.
        self.next_alpha_ns = self.next_increase_ns = self.next_decrease_ns = 0

        # `armed`: feedback has arrived at least once, so the alpha and decrease timers run.
        # `increase_armed`: there has been a cut, so the increase timer runs.
        self.armed = self.increase_armed = False

        # Feedback that the next alpha update, or the next check for a cut, has yet to see.
        self.alpha_pending = self.decrease_pending = False

    @property
    def alpha(self) -> float:
        """Congestion estimate as a fraction."""
        return self.alpha_q63 / DCQCN_ALPHA_ONE

    @property
    def rate_floor(self) -> int:
        """Lower bound of the rate, in bits/s.

        A cut stops at `min_rate`, but an increase averages two rates with separately floored
        halves, which can lose a bit/s when `min_rate` is odd.
        """
        return 2 * ((self.min_rate - 1) // 2)

    def on_feedback(self, now_ns: int) -> Firings:
        """Apply strictly earlier timers, then record one CNP or ECN echo."""
        if not self.armed:
            # The first mark requests a cut but does not count in the EWMA (the moving average
            # that is alpha). It also starts the alpha and decrease timers.
            self.armed = self.decrease_pending = True
            self.next_alpha_ns = now_ns + self.alpha_resume_interval_ns
            self.next_decrease_ns = now_ns + self.rate_decrease_interval_ns + 1
            return 0, 0, 0

        # Timers due at this very nanosecond stay unapplied, so that they see this mark.
        counts = self.advance(now_ns, inclusive=False)
        self.alpha_pending = self.decrease_pending = True
        return counts

    def advance(self, now_ns: int, *, inclusive: bool = True) -> Firings:
        """Settle all timers through ``now_ns``. A completing ACK excludes ties.

        With `inclusive=False`, only timers due before `now_ns` are applied.
        """
        # Before the first feedback no timer runs.
        if not self.armed:
            return 0, 0, 0

        # `bound` is the first nanosecond that is left out.
        bound = now_ns + int(inclusive)

        # Apply the cuts and increases, then the alpha updates that no cut needed.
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

        A pacing tick is an instant at which a sender may send; a tick at t uses bound t + 1.
        Alpha updates that no cut reads stay pending until the next mark, cut or full state sample
        (`advance`).
        """
        ticks = increases = cuts = 0

        # Replay the timers in time order, one instant per pass.
        while True:
            # A timer with nothing to do is treated as due at the bound, so never applied.
            inc = self.next_increase_ns if self.increase_armed else bound_ns
            dec = self.next_decrease_ns if self.decrease_pending else bound_ns
            if min(inc, dec) >= bound_ns:
                return ticks, increases, cuts

            # At one instant the order is alpha, then increase, then cut. A cut reads alpha, so
            # alpha is brought up to date first.
            if dec <= inc:
                ticks += self._alpha_through(dec)
            if inc <= dec:
                self._increase()
                increases += 1
            if dec <= inc:
                self._decrease()
                cuts += 1

    def _alpha_through(self, now_ns: int) -> int:
        """Apply the alpha updates due up to and including `now_ns`. Return how many."""
        if now_ns < self.next_alpha_ns:
            return 0

        # Count them all at once, and move the timer past `now_ns`.
        ticks = (now_ns - self.next_alpha_ns) // self.alpha_resume_interval_ns + 1
        self.next_alpha_ns += ticks * self.alpha_resume_interval_ns

        # Each update is alpha = (1 - g) * alpha, plus g if a mark arrived in the interval.
        # Only the first tick can see a mark. Floor each decay individually.
        keep = DCQCN_ALPHA_ONE - self.g_q63
        self.alpha_q63 = keep * self.alpha_q63 // DCQCN_ALPHA_ONE
        if self.alpha_pending:
            self.alpha_q63 += self.g_q63
            self.alpha_pending = False

        # The other updates only decay alpha. Stop early if that no longer changes it.
        for _ in range(ticks - 1):
            if not self.alpha_q63 or not self.g_q63:
                break
            self.alpha_q63 = keep * self.alpha_q63 // DCQCN_ALPHA_ONE

        return ticks

    def _increase(self) -> None:
        """Apply one firing of the increase timer."""
        # Fast recovery holds the target fixed, followed by AI, then HAI. So exactly one firing
        # per cut adds `ai_rate`, and every later one adds `hai_rate`.
        first_ai = self.fast_recovery_times
        if self.stage >= first_ai:
            step = self.ai_rate if self.stage == first_ai else self.hai_rate
            self.target_rate = min(self.max_rate, self.target_rate + step)

        # Go halfway to the target. Flooring both halves can leave the rate 1 bit/s short of it.
        self.rate = self.rate // 2 + self.target_rate // 2

        # There is nothing to tell apart beyond the first hyper increase, so stop counting there.
        self.stage = min(self.stage + 1, first_ai + 1)
        self.next_increase_ns += self.rp_timer_ns

    def _decrease(self) -> None:
        """Cut the rate at a check that has seen feedback, and restart the increases."""
        # Remember the rate before the cut as the new target. Unless clamping, keep the old target
        # if the rate has not increased since the last cut.
        if self.clamp_target_rate or self.stage:
            self.target_rate = self.rate

        # Round the reduction R * alpha / 2 up to a whole bit/s.
        divisor = 2 * DCQCN_ALPHA_ONE
        reduction = (self.rate * self.alpha_q63 + divisor - 1) // divisor
        self.rate = max(self.min_rate, self.rate - reduction)

        # Back to fast recovery. This feedback is now used up.
        self.stage = 0
        self.decrease_pending = False
        self.increase_armed = True

        # The increase timer restarts from this check, and the next check is one period later.
        self.next_increase_ns = self.next_decrease_ns + self.rp_timer_ns
        self.next_decrease_ns += self.rate_decrease_interval_ns
