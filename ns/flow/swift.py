"""Swift, Kumar et al., SIGCOMM 2020, Algorithm 1 and §§3.3–3.5.

Windows are floating-point packet counts. The fabric target scales over the
configured window bounds. The optional endpoint uses the paper's delay signal
with a caller-supplied target, without modeling the Days NIC buffer. As in
Days, loss affects the fabric window and five consecutive timeouts reset it.
The transport measures delays, detects losses and enforces the pacing gap.
"""

import math


class Swift:
    """Delay-based windows in packets, with all times and delays in seconds.

    Set ``hops`` to the forward path length. Each hop adds ``hop`` seconds to
    the fabric target. Small windows get up to ``flow_scale`` extra seconds.
    Set ``endpoint_target`` to also control the smoothed endpoint delay.
    """

    def __init__(
        self,
        *,
        base_target: float = 25e-6,
        hops: int = 0,
        hop: float = 1e-6,
        flow_scale: float = 0,
        min_cwnd: float = 0.001,
        max_cwnd: float = 1000,
        initial_cwnd: float = 1,
        ai: float = 1,
        beta: float = 0.8,
        max_cut: float = 0.5,
        endpoint_target: float | None = None,
        ema_alpha: float = 0.25,
    ) -> None:
        if not 0 < min_cwnd <= initial_cwnd <= max_cwnd < math.inf:
            raise ValueError("Swift requires 0 < min_cwnd <= initial_cwnd <= max_cwnd")
        if not 0 < base_target < math.inf or hops < 0:
            raise ValueError("Swift needs a positive base_target and nonnegative hops")
        if not (0 <= hop < math.inf and 0 <= flow_scale < math.inf):
            raise ValueError("Swift hop and flow_scale must be finite and nonnegative")
        if not (0 <= ai < math.inf and 0 <= beta <= 1 and 0 <= max_cut < 1):
            raise ValueError("Swift needs ai >= 0, beta in [0, 1], max_cut in [0, 1)")
        if endpoint_target is not None and not 0 < endpoint_target < math.inf:
            raise ValueError("Swift endpoint_target must be positive and finite")
        if not 0 < ema_alpha <= 1:
            raise ValueError("Swift ema_alpha must be in (0, 1]")

        self.min_cwnd = min_cwnd
        self.max_cwnd = max_cwnd
        self.ai = ai
        self.beta = beta
        self.max_cut = max_cut
        self._path_target = base_target + hops * hop
        self.flow_scale = flow_scale
        self.fabric_window = initial_cwnd
        self.endpoint_target = endpoint_target
        self.endpoint_window = max_cwnd if endpoint_target is None else initial_cwnd
        self.ema_alpha = ema_alpha
        self._endpoint_delay: float | None = None
        self._fabric_decrease = self._endpoint_decrease = -math.inf
        self._timeouts = 0
        self._now = 0.0
        self.rtt = self.target_delay  # initial estimate before the first sample

    @property
    def target_delay(self) -> float:
        """Scale linearly in 1/sqrt(window) between the two window bounds."""
        if not self.flow_scale or self.min_cwnd == self.max_cwnd:
            return self._path_target
        low = 1 / math.sqrt(self.max_cwnd)
        high = 1 / math.sqrt(self.min_cwnd)
        position = (1 / math.sqrt(self.fabric_window) - low) / (high - low)
        return self._path_target + self.flow_scale * position

    @property
    def cwnd(self) -> float:
        """The smaller window limits the number of packets in flight."""
        return min(self.fabric_window, self.endpoint_window)

    @property
    def gap(self) -> float:
        """Seconds between single packets when the window is below one."""
        return self.rtt / self.cwnd if self.cwnd < 1 else 0.0

    def on_ack(
        self,
        now: float,
        delay: float,
        *,
        num_acked: int = 1,
        rtt: float | None = None,
        endpoint_delay: float = 0,
    ) -> None:
        """Use instantaneous fabric delay and optionally filtered endpoint delay.

        ``num_acked`` counts newly acknowledged packets. The RTT for the
        decrease guard and gap defaults to the sum of both measured delays.
        """
        if not (0 <= delay < math.inf and 0 <= endpoint_delay < math.inf):
            raise ValueError("Swift delays must be finite and nonnegative")
        if num_acked < 0:
            raise ValueError("Swift num_acked must be nonnegative")
        self._set_time(now, delay + endpoint_delay if rtt is None else rtt)
        self._timeouts = 0
        self.fabric_window, self._fabric_decrease = self._adjust(
            self.fabric_window, self._fabric_decrease,
            delay, self.target_delay, num_acked,
        )
        if self.endpoint_target is not None:
            if self._endpoint_delay is None:
                self._endpoint_delay = endpoint_delay
            else:
                self._endpoint_delay += self.ema_alpha * (
                    endpoint_delay - self._endpoint_delay
                )
            self.endpoint_window, self._endpoint_decrease = self._adjust(
                self.endpoint_window, self._endpoint_decrease,
                self._endpoint_delay, self.endpoint_target, num_acked,
            )

    def on_loss(
        self, now: float, *, timeout: bool = False, rtt: float | None = None,
    ) -> None:
        """Report fast recovery or a timeout, reusing the last RTT by default."""
        self._set_time(now, self.rtt if rtt is None else rtt)
        self._timeouts = self._timeouts + 1 if timeout else 0
        self.fabric_window, self._fabric_decrease = self._adjust(
            self.fabric_window, self._fabric_decrease, None, self.target_delay, 0
        )

    def _set_time(self, now: float, rtt: float) -> None:
        if not math.isfinite(now) or now < self._now:
            raise ValueError("Swift time must be finite and nondecreasing")
        if not 0 <= rtt < math.inf:
            raise ValueError("Swift RTT must be finite and nonnegative")
        self._now = now
        self.rtt = rtt

    def _adjust(
        self, window: float, last_decrease: float, delay: float | None,
        target: float, num_acked: int,
    ) -> tuple[float, float]:
        """Apply Algorithm 1 to one window. A missing delay denotes loss."""
        previous = window
        # Subtracting timestamps and adding hop delays can round opposite ways.
        slack = 4 * math.ulp(max(self._now, target))
        if delay is not None and abs(delay - target) <= slack:
            delay = target
        if self._timeouts >= 5:
            window = self.min_cwnd
        elif delay is not None and delay < target:
            window += self.ai * num_acked / max(1, window)
        elif self._now + slack >= last_decrease + self.rtt:
            cut = self.max_cut
            if delay is not None:
                cut = min(cut, self.beta * (delay - target) / delay)
            window *= 1 - cut
        window = min(self.max_cwnd, max(self.min_cwnd, window))
        if window <= previous:  # line 27 includes unchanged windows
            last_decrease = self._now
        return window, last_decrease
