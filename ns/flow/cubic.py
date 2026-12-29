"""RFC 9438 CUBIC with Days' fixed-point windows and NewReno recovery.

CUBIC is a loss-based TCP controller: a lost packet is its sign of congestion. Its congestion window
is how many bytes may be in flight (sent and not yet acknowledged). On a loss it sets the slow-start
threshold, `ssthresh`, to 0.7 of what was in flight. Three duplicate ACKs start "fast recovery",
after which the window equals that threshold; a retransmission timeout sets the window to one
segment. Below the threshold, in "slow start", the window grows by the acknowledged data, at most
one segment per ACK. From the threshold on, in "congestion avoidance", the window follows a cubic
curve of the time since avoidance began, an "epoch":

    W(t) = C * (t - K)**3 + W_max

W is a window in segments (full packets of `mss` bytes), t is in seconds, and C (0.4 segments/s^3)
sets how steep the curve is. W_max is the plateau, normally the window at which the last loss
happened. K is the time the curve takes to climb from the window at the start of the epoch back to
W_max. So the window first rises quickly, flattens near W_max, where trouble is expected, and then
rises ever faster to look for more room. The curve depends on elapsed time rather than on the number
of round trips, so flows with long round-trip times (RTT) are not held back as much as in Reno.

On short, slow paths Reno would grow faster than this curve. CUBIC therefore also estimates the
window that Reno would have, `W_est`, and uses it while it is the larger (the "TCP-friendly
region").

Days, a simulator written in Rust, uses Reno slow start without HyStart++ (an extension that ends
slow start early when delays rise), a TCP-friendly estimate updated on every avoidance ACK, and a
three-MSS inflation during fast recovery.

Windows use a billion units per segment, held in integers, so that every run and both simulators
compute exactly the same values. Each division truncates and K is floored to a whole nanosecond, as
in Days' executor/src/tcp.rs.
"""

import math
from fractions import Fraction

from ns.flow.cc import LossBasedCongestionControl, windows_after_timeout
from ns.utils.schedule import NS_PER_SECOND, seconds, to_ns


def _cube_root(value: int) -> int:
    """Largest integer whose cube fits, including exact cubes.

    A floating-point cube root could land just above or below a whole number, so search instead.
    """
    # Start with low**3 <= value < high**3: a cube root has about a third as many bits.
    low, high = 0, 1 << ((value.bit_length() + 2) // 3)

    # Halve the interval while keeping that true.
    while high - low > 1:
        mid = (low + high) // 2
        if mid**3 <= value:
            low = mid
        else:
            high = mid

    return low


class TCPCubic(LossBasedCongestionControl):
    """Expose byte windows and time in seconds, retaining scaled state.

    The integer attributes ending in `_scaled` are windows in billionths of a segment, and those
    ending in `_ns` are times in nanoseconds. Properties convert them to bytes, segments and
    seconds for the outside.

    The initial window is at least one MSS so a complete segment fits. The loss factor beta is the
    fraction retained. Days fixes beta at 7/10 and C at 2/5. Scripts can still supply their own
    ratios.

    Parameters
    ----------
    mss: int
        maximum segment size in bytes. Defaults to 512.
    cwnd: int
        initial congestion window in bytes, raised to mss if smaller. Defaults to 512.
    ssthresh: int
        initial slow-start threshold in bytes. Defaults to 65535.
    beta: float
        the fraction of the window kept at a loss, between 0 and 1. Defaults to 0.7.
    cubic_constant: float
        C of the cubic curve, in segments/s^3. Defaults to 0.4.
    debug: bool
        whether to print more verbose debug information. Defaults to False.
    """

    # Window units in one segment.
    scale = 1_000_000_000

    # No window grows beyond this many segments, in units in `_limit`.
    max_window_segments = 2_000_000
    _limit = scale * max_window_segments

    def __init__(
        self,
        mss: int = 512,
        cwnd: int = 512,
        ssthresh: int = 65535,
        beta: float = 0.7,
        cubic_constant: float = 0.4,
        debug: bool = False,
    ) -> None:
        if mss <= 0:
            raise ValueError("CUBIC MSS must be positive.")

        # This also stores the two windows, through the property setters below.
        super().__init__(mss, max(mss, cwnd), ssthresh, debug)
        if not 0 < beta < 1:
            raise ValueError("beta must be a retained fraction between zero and one")
        if not math.isfinite(cubic_constant) or cubic_constant <= 0:
            raise ValueError("cubic_constant must be finite and positive")

        # The two constants of the algorithm, as given.
        self.beta = beta
        self.cubic_c = cubic_constant

        # Switches for two parts of RFC 9438. Fast convergence lowers the plateau when the window
        # at a loss is below the previous plateau, to leave room for newer flows. TCP friendliness
        # uses Reno's window while that is larger than the curve.
        self.fast_convergence = True
        self.tcp_friendliness = True

        # The same constants as exact integer ratios. Reading the decimal text of 0.7 gives 7/10,
        # not the binary number closest to it.
        self._beta_ratio = Fraction(str(beta)).as_integer_ratio()

        # Convert C from segments/s³ to scaled segments/ns³ once.
        c = Fraction(str(cubic_constant)) * self.scale / NS_PER_SECOND**3
        self._num, self._den = c.as_integer_ratio()

        # Windows in billionths of a segment: the window just before the latest loss, the plateau
        # W_max of the curve, and the estimate of Reno's window. Zero means not set.
        self.w_last_max_scaled = 0
        self.w_max_scaled = 0
        self.w_est_scaled = 0

        # The curve's K, and when the current epoch began (None between epochs), in ns.
        self.k_ns = 0
        self.epoch_start_ns: int | None = None

        # Smoothed round-trip time in ns. Zero until the first sample.
        self.srtt_ns = 0

        # The window does not grow while this is True.
        self.in_fast_recovery = False

    def _scaled(self, size: float) -> int:
        """Convert bytes to scaled segments before applying any ratios."""
        return int(size * self.scale // self.mss)

    @property
    def cwnd_bytes(self) -> int:
        """Whole bytes the sender may use, without rounding up any residue."""
        return self._in_bytes(self.cwnd_scaled)

    # The window and threshold in bytes, as the base class knows them. Reading one gives a float,
    # which may include a fraction of a byte. Setting one truncates to whole units.

    @property
    def cwnd(self) -> float:
        return self.cwnd_scaled * self.mss / self.scale

    @cwnd.setter
    def cwnd(self, value: float) -> None:
        self.cwnd_scaled = min(self._limit, self._scaled(value))

    @property
    def ssthresh(self) -> float:
        return self.ssthresh_scaled * self.mss / self.scale

    @ssthresh.setter
    def ssthresh(self, value: float) -> None:
        self.ssthresh_scaled = self._scaled(value)

    # The plateau and the window before the latest loss, in segments.

    @property
    def W_max(self) -> float:
        return self.w_max_scaled / self.scale

    @W_max.setter
    def W_max(self, value: float) -> None:
        self.w_max_scaled = int(value * self.scale)

    @property
    def W_last_max(self) -> float:
        return self.w_last_max_scaled / self.scale

    @W_last_max.setter
    def W_last_max(self, value: float) -> None:
        self.w_last_max_scaled = int(value * self.scale)

    # The times below are in seconds. Setting one rounds to the nearest nanosecond.

    @property
    def epoch_start(self) -> float | None:
        return None if self.epoch_start_ns is None else seconds(self.epoch_start_ns)

    @epoch_start.setter
    def epoch_start(self, value: float | None) -> None:
        self.epoch_start_ns = None if value is None else to_ns(value)

    @property
    def K(self) -> float:
        return seconds(self.k_ns)

    @K.setter
    def K(self, value: float) -> None:
        self.k_ns = to_ns(value)

    @property
    def srtt(self) -> float:
        return seconds(self.srtt_ns)

    @srtt.setter
    def srtt(self, value: float) -> None:
        self.srtt_ns = to_ns(value)

    def ack_received(
        self,
        rtt: float | None = 0,
        current_time: float = 0,
        acknowledged_bytes: int | None = None,
    ) -> None:
        """Update SRTT even on recovery ACKs, with growth only outside recovery.

        `rtt` (None if the ACK gives no sample) and `current_time` are in seconds. Without
        `acknowledged_bytes`, the ACK counts as one MSS.
        """
        self.flight_size = None

        # Average in the new sample with weight 1/8, rounding down to whole ns.
        if rtt is not None:
            sample = max(1, to_ns(rtt))
            self.srtt_ns = (7 * self.srtt_ns + sample) // 8 if self.srtt_ns else sample

        acked = self.mss if acknowledged_bytes is None else acknowledged_bytes
        if acked <= 0 or self.in_fast_recovery:
            return

        if self.cwnd_scaled < self.ssthresh_scaled:
            # Slow start: grow by the acknowledged data, at most one segment per ACK.
            increase = min(self.scale, self._scaled(acked))
            self.cwnd_scaled = min(self._limit, self.cwnd_scaled + increase)

            # The last step may pass the threshold. The epoch starts from where the window is.
            if self.cwnd_scaled >= self.ssthresh_scaled:
                self._start_epoch(to_ns(current_time))
        else:
            self._congestion_avoidance_ack(rtt, current_time, acked)

    def _congestion_avoidance_ack(
        self,
        rtt: float | None,
        current_time: float,
        acknowledged_bytes: int,
    ) -> None:
        # The curve needs the time and the smoothed RTT, not this one sample.
        self.cubic_update(current_time, acknowledged_bytes)

    def _start_epoch(self, now: int) -> None:
        """Begin a new run of congestion avoidance at `now`, in nanoseconds."""
        self.epoch_start_ns = now

        # With no earlier peak (no loss yet, or a timeout forgot it), the curve starts at its
        # plateau. The window before the latest loss is only filled in if there has been no loss.
        self.w_max_scaled = self.w_max_scaled or self.cwnd_scaled
        self.w_last_max_scaled = self.w_last_max_scaled or self.cwnd_scaled

        # The Reno estimate starts from the current window.
        self.w_est_scaled = self.cwnd_scaled

        # Solve W(0) = cwnd for K, that is K = cube root of (W_max - cwnd) / C. The division and
        # the root both round down. K is zero if the window is already at or above the plateau.
        gap = max(0, self.w_max_scaled - self.cwnd_scaled)
        self.k_ns = _cube_root(gap * self._den // self._num)

    def _target(self, elapsed: int) -> int:
        """The cubic curve W(t), `elapsed` ns into the epoch, from 1 segment to the maximum."""
        # Truncate the magnitude toward zero on both sides of the peak.
        delta = elapsed - self.k_ns
        change = abs(delta) ** 3 * self._num // self._den
        target = self.w_max_scaled + (change if delta >= 0 else -change)
        return min(self._limit, max(self.scale, target))

    def cubic_update(
        self,
        current_time: float,
        acknowledged_bytes: int | None = None,
    ) -> None:
        """Choose the friendly estimate or one bounded cubic step (RFC 9438 §4)."""
        # An epoch may not have begun yet, for instance after a fast recovery that ended without a
        # known time.
        now = to_ns(current_time)
        if self.epoch_start_ns is None:
            self._start_epoch(now)
        assert self.epoch_start_ns is not None

        elapsed = max(0, now - self.epoch_start_ns)
        cwnd = self.cwnd_scaled
        acked = self._scaled(self.mss if acknowledged_bytes is None else acknowledged_bytes)

        # First, move the Reno estimate. It grows by `alpha` segments for each window's worth of
        # acknowledged data, with alpha = gain / cost. A smaller alpha than Reno's 1 makes up for
        # the gentler cut: alpha is 3 * (1 - beta) / (1 + beta), which is 9/17 for beta=0.7, until
        # W_est reaches the pre-loss window.
        if self.w_est_scaled < self.w_last_max_scaled:
            num, den = self._beta_ratio
            gain, cost = 3 * (den - num), den + num
        else:
            gain, cost = 1, 1
        growth = acked * gain * self.scale // (cost * cwnd)
        self.w_est_scaled = min(self._limit, self.w_est_scaled + growth)

        # TCP-friendly region: the curve is below Reno now, so follow Reno. Never shrink.
        if self.tcp_friendliness and self._target(elapsed) < self.w_est_scaled:
            self.cwnd_scaled = max(cwnd, self.w_est_scaled)
        else:
            # Aim for where the curve will be one round trip from now, but no lower than the
            # window and no higher than 1.5 times it.
            target = self._target(elapsed + self.srtt_ns)
            target = min(cwnd + cwnd // 2, max(cwnd, target))

            # Take one step: the remaining distance divided by the window in segments. A window
            # of ACKs, one per segment, then covers about the whole distance. The step is the same
            # however many bytes this ACK covers.
            step = (target - cwnd) * self.scale // cwnd
            self.cwnd_scaled = min(self._limit, cwnd + step)

    def _in_bytes(self, window: int) -> int:
        """Whole bytes in a scaled window."""
        return window * self.mss // self.scale

    def _threshold(self, flight: int) -> int:
        """The fraction beta of a scaled flight, and at least two segments."""
        num, den = self._beta_ratio
        return max(2 * self.scale, min(self._limit, flight) * num // den)

    def _end_epoch(self) -> None:
        """A loss ends the epoch. The windows are left to the caller."""
        self.epoch_start_ns = None
        self.k_ns = self.w_est_scaled = 0
        self.flight_size = None

    def consecutive_dupacks_received(self, packet: object | None = None) -> None:
        """Cut from actual flight, applying fast convergence to the peak."""
        # Cut from the bytes in flight if the sender reported them, else from the window. Remember
        # the window at the loss.
        flight = self.cwnd_scaled if self.flight_size is None else self._scaled(self.flight_size)
        self.ssthresh_scaled = self._threshold(flight)
        self.w_last_max_scaled = self.cwnd_scaled
        self._end_epoch()

        # Set the plateau to the window at the loss. If that is below the previous plateau, the
        # flow's share is shrinking, so fast convergence sets it lower still, at (1 + beta) / 2
        # of the window.
        num, den = self._beta_ratio
        if self.fast_convergence and self.cwnd_scaled < self.w_max_scaled:
            self.w_max_scaled = self.cwnd_scaled * (den + num) // (2 * den)
        else:
            self.w_max_scaled = self.cwnd_scaled

        # Three more segments for the three duplicate ACKs, as in Reno.
        self.cwnd_scaled = min(self._limit, self.ssthresh_scaled + 3 * self.scale)
        self.in_fast_recovery = True

    def more_dupacks_received(self, packet: object | None = None) -> None:
        """In fast recovery, add one segment for the one that has left the network."""
        if self.in_fast_recovery:
            self.cwnd_scaled = min(self._limit, self.cwnd_scaled + self.scale)
        self.flight_size = None

    def partial_ack_received(self, acknowledged_bytes: int, current_time: float) -> None:
        """Take the acknowledged data out of the window, keeping one segment if it was full.

        The window does not fall below one segment.
        """
        debit = self._scaled(acknowledged_bytes)
        if debit >= self.scale:
            debit -= self.scale
        self.cwnd_scaled = max(self.scale, self.cwnd_scaled - debit)
        self.flight_size = None

    def dupack_over(self, current_time: float | None = None) -> None:
        """Start the next epoch at the full ACK, if its time is known."""
        # Drop the extra window that recovery added.
        self.cwnd_scaled = self.ssthresh_scaled
        self.in_fast_recovery = False
        self.flight_size = None
        if current_time is not None:
            self._start_epoch(to_ns(current_time))

    def timer_expired(self, packet: object | None = None) -> None:
        """Forget the peak but keep the pre-loss window and the RTT estimate.

        Slow start follows, from one segment up to the new threshold.
        """
        # RFC 9438 §4.1.2 remembers the window at the time of the last cut. During a fast recovery
        # that is the threshold, because duplicate ACKs have added to the window.
        flight = self.flight_size
        if flight is None:
            flight = Fraction(self.cwnd_scaled * self.mss, self.scale)
        self.ssthresh_scaled, self.w_last_max_scaled = windows_after_timeout(
            self._repair,
            flight,
            self.cwnd_scaled,
            self.ssthresh_scaled,
            self.scale,
            self.w_last_max_scaled,
            to_bytes=self._in_bytes,
            cut=lambda size: self._threshold(self._scaled(size)),
        )
        self._repair = None
        self._end_epoch()

        # Back to one segment. A plateau of zero makes the next epoch start its curve at the window
        # it has by then.
        self.cwnd_scaled = self.scale
        self.w_max_scaled = 0
        self.in_fast_recovery = False
