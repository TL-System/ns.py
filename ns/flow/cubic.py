"""RFC 9438 CUBIC with Days' fixed-point windows and NewReno recovery.

Days uses Reno slow start without HyStart++, a TCP-friendly estimate updated
on every avoidance ACK, and a three-MSS inflation during fast recovery.
Windows use a billion units per segment. Each division truncates and K is
floored to a whole nanosecond, as in Days' executor/src/tcp.rs.
"""

import math
from fractions import Fraction

from ns.flow.cc import LossBasedCongestionControl
from ns.utils.schedule import NS_PER_SECOND, seconds, to_ns


def _cube_root(value: int) -> int:
    """Largest integer whose cube fits, including exact cubes."""
    low, high = 0, 1 << ((value.bit_length() + 2) // 3)
    while high - low > 1:
        mid = (low + high) // 2
        if mid**3 <= value:
            low = mid
        else:
            high = mid
    return low


class TCPCubic(LossBasedCongestionControl):
    """Expose byte windows and time in seconds, retaining scaled state.

    The initial window is at least one MSS so a complete segment fits.
    The loss factor beta is the fraction retained. Days fixes beta at 7/10
    and C at 2/5. Scripts can still supply their own ratios.
    """

    scale = 1_000_000_000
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
        super().__init__(mss, max(mss, cwnd), ssthresh, debug)
        if not 0 < beta < 1:
            raise ValueError("beta must be a retained fraction between zero and one")
        if not math.isfinite(cubic_constant) or cubic_constant <= 0:
            raise ValueError("cubic_constant must be finite and positive")
        self.beta = beta
        self.cubic_c = cubic_constant
        self.fast_convergence = True
        self.tcp_friendliness = True
        self._beta = Fraction(str(beta)).as_integer_ratio()
        # Convert C from segments/s³ to scaled segments/ns³ once.
        c = Fraction(str(cubic_constant)) * self.scale / NS_PER_SECOND**3
        self._num, self._den = c.as_integer_ratio()
        self.w_last_max_scaled = 0
        self.w_max_scaled = 0
        self.w_est_scaled = 0
        self.k_ns = 0
        self.epoch_start_ns: int | None = None
        self.srtt_ns = 0
        self.in_fast_recovery = False

    def _scaled(self, size: float) -> int:
        """Convert bytes to scaled segments before applying any ratios."""
        return int(size * self.scale // self.mss)

    @property
    def cwnd_bytes(self) -> int:
        """Whole bytes the sender may use, without rounding up any residue."""
        return self.cwnd_scaled * self.mss // self.scale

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
        """Update SRTT even on recovery ACKs, with growth only outside recovery."""
        self.flight_size = None
        if rtt is not None:
            sample = max(1, to_ns(rtt))
            self.srtt_ns = (7 * self.srtt_ns + sample) // 8 if self.srtt_ns else sample
        acked = self.mss if acknowledged_bytes is None else acknowledged_bytes
        if acked <= 0 or self.in_fast_recovery:
            return
        if self.cwnd_scaled < self.ssthresh_scaled:
            increase = min(self.scale, self._scaled(acked))
            self.cwnd_scaled = min(self._limit, self.cwnd_scaled + increase)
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
        self.cubic_update(current_time, acknowledged_bytes)

    def _start_epoch(self, now: int) -> None:
        self.epoch_start_ns = now
        self.w_max_scaled = self.w_max_scaled or self.cwnd_scaled
        self.w_last_max_scaled = self.w_last_max_scaled or self.cwnd_scaled
        self.w_est_scaled = self.cwnd_scaled
        gap = max(0, self.w_max_scaled - self.cwnd_scaled)
        self.k_ns = _cube_root(gap * self._den // self._num)

    def _target(self, elapsed: int) -> int:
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
        now = to_ns(current_time)
        if self.epoch_start_ns is None:
            self._start_epoch(now)
        assert self.epoch_start_ns is not None
        elapsed = max(0, now - self.epoch_start_ns)
        cwnd = self.cwnd_scaled
        acked = self._scaled(
            self.mss if acknowledged_bytes is None else acknowledged_bytes
        )
        # Alpha is 9/17 for beta=0.7 until W_est reaches the pre-loss window.
        if self.w_est_scaled < self.w_last_max_scaled:
            num, den = self._beta
            gain, cost = 3 * (den - num), den + num
        else:
            gain, cost = 1, 1
        growth = acked * gain * self.scale // (cost * cwnd)
        self.w_est_scaled = min(self._limit, self.w_est_scaled + growth)
        if self.tcp_friendliness and self._target(elapsed) < self.w_est_scaled:
            self.cwnd_scaled = max(cwnd, self.w_est_scaled)
        else:
            target = self._target(elapsed + self.srtt_ns)
            target = min(cwnd + cwnd // 2, max(cwnd, target))
            step = (target - cwnd) * self.scale // cwnd
            self.cwnd_scaled = min(self._limit, cwnd + step)

    def _reduce(self) -> None:
        flight = self.cwnd_scaled
        if self.flight_size is not None:
            flight = min(self._limit, self._scaled(self.flight_size))
        num, den = self._beta
        self.ssthresh_scaled = max(2 * self.scale, flight * num // den)
        self.w_last_max_scaled = self.cwnd_scaled
        self.epoch_start_ns = None
        self.k_ns = self.w_est_scaled = 0
        self.flight_size = None

    def consecutive_dupacks_received(self, packet: object | None = None) -> None:
        """Cut from actual flight, applying fast convergence to the peak."""
        self._reduce()
        num, den = self._beta
        if self.fast_convergence and self.cwnd_scaled < self.w_max_scaled:
            self.w_max_scaled = self.cwnd_scaled * (den + num) // (2 * den)
        else:
            self.w_max_scaled = self.cwnd_scaled
        self.cwnd_scaled = min(self._limit, self.ssthresh_scaled + 3 * self.scale)
        self.in_fast_recovery = True

    def more_dupacks_received(self, packet: object | None = None) -> None:
        if self.in_fast_recovery:
            self.cwnd_scaled = min(self._limit, self.cwnd_scaled + self.scale)
        self.flight_size = None

    def partial_ack_received(
        self, acknowledged_bytes: int, current_time: float
    ) -> None:
        debit = self._scaled(acknowledged_bytes)
        if debit >= self.scale:
            debit -= self.scale
        self.cwnd_scaled = max(self.scale, self.cwnd_scaled - debit)
        self.flight_size = None

    def dupack_over(self, current_time: float | None = None) -> None:
        """Start the next epoch at the full ACK, if its time is known."""
        self.cwnd_scaled = self.ssthresh_scaled
        self.in_fast_recovery = False
        self.flight_size = None
        if current_time is not None:
            self._start_epoch(to_ns(current_time))

    def timer_expired(self, packet: object | None = None) -> None:
        """Forget the peak but keep the pre-loss window and the RTT estimate."""
        self._reduce()
        self.cwnd_scaled = self.scale
        self.w_max_scaled = 0
        self.in_fast_recovery = False
