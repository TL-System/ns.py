"""HPCC, Li et al., SIGCOMM 2019, §3.2 Algorithm 1 (aggregate window).

As in Days, utilization starts at one, the default additive step is one MTU
and the pacing rate has configurable bounds. The first ACK seeds the hop
counters. Calculations use floating point and assume a fixed path with
unwrapped counters. The transport supplies telemetry and paces packets.
"""

import math
from collections.abc import Sequence

# Queue bytes, timestamp in seconds, cumulative transmitted bytes, link bits/s.
type Hop = tuple[int, float, int, float]


class HPCC:
    """Control a byte window (``cwnd``) and a ``pacing_rate`` in bits/s.

    ``base_rtt`` is the unloaded round trip in seconds, ``max_rate`` the
    host link rate. ``target`` is the desired fraction of link capacity.
    """

    def __init__(
        self,
        base_rtt: float,
        max_rate: float,
        *,
        mtu: int = 1000,
        target: float = 0.95,
        ai_bytes: int | None = None,
        max_stage: int = 5,
        min_rate: float = 100e6,
    ) -> None:
        if not 0 < base_rtt < math.inf:
            raise ValueError("HPCC requires a positive finite base_rtt")
        if not 0 < min_rate <= max_rate < math.inf:
            raise ValueError("HPCC requires 0 < min_rate <= max_rate")
        if not 0 < target <= 1:
            raise ValueError("HPCC target must be in (0, 1]")
        if mtu <= 0 or (ai_bytes is not None and ai_bytes < 0) or max_stage < 0:
            raise ValueError("HPCC requires mtu > 0, ai_bytes >= 0 and max_stage >= 0")
        self.base_rtt = base_rtt
        self.max_rate = max_rate
        self.min_rate = min_rate
        self.target = target
        self.ai_bytes = mtu if ai_bytes is None else ai_bytes
        self.max_stage = max_stage

        # The host bandwidth-delay product in bytes starts us at line rate.
        self.cwnd = max_rate * base_rtt / 8
        self.pacing_rate = max_rate
        self.utilization = 1.0
        self._committed_window = self.cwnd
        self._stage = 0
        self._last_update_seq = 0
        self._previous: tuple[Hop, ...] = ()
        self._now = 0.0

    def on_ack(
        self, now: float, ack: int, next_seq: int, hops: Sequence[Hop],
    ) -> None:
        """Read an ACK at ``now`` seconds, before sending more data.

        ``ack`` and ``next_seq`` are the cumulative ACK and next send sequence
        in the same units. Each hop supplies (queue bytes, timestamp in
        seconds, transmitted bytes, link rate in bits/s), in path order.
        Missing or stale telemetry leaves the previous snapshot intact.
        """
        if not math.isfinite(now) or now < self._now:
            raise ValueError("HPCC time must be finite and nondecreasing")
        self._now = now
        if not hops:
            return
        if self._previous and len(hops) != len(self._previous):
            raise ValueError("HPCC requires the same path on successive ACKs")
        for queue, timestamp, sent, rate in hops:
            if not 0 < rate < math.inf:
                raise ValueError("HPCC requires a positive finite link rate")
            if not math.isfinite(timestamp) or queue < 0 or sent < 0:
                raise ValueError("HPCC needs finite timestamps and nonnegative bytes")
        if not self._previous:
            self._previous = tuple(hops)
            self._last_update_seq = next_seq
            return

        # Algorithm 1 uses the interval of the busiest hop for the EWMA.
        busiest = -1.0
        weight = 0.0
        for old, hop in zip(self._previous, hops, strict=True):
            old_queue, old_time, old_sent, _ = old
            queue, timestamp, sent, rate = hop
            elapsed = timestamp - old_time
            if elapsed <= 0:
                return
            if sent < old_sent:
                raise ValueError("HPCC transmitted bytes must be cumulative")
            # Both terms are bytes/s. Compare their sum with link capacity
            # in bits/s, counting only queue bytes present at both samples.
            queued = min(old_queue, queue) / self.base_rtt
            transmitted = (sent - old_sent) / elapsed
            load = 8 * (queued + transmitted) / rate
            if load > busiest:
                busiest = load
                weight = min(elapsed / self.base_rtt, 1.0)
        self._previous = tuple(hops)
        self.utilization = (1 - weight) * self.utilization + weight * busiest
        # A few clock ulps over one base RTT can move an exact target
        # sample below the threshold, incorrectly advancing the AI stage.
        if abs(self.utilization - self.target) <= 4 * math.ulp(now) / self.base_rtt:
            self.utilization = self.target
        self._update_window(ack, next_seq)

    def _update_window(self, ack: int, next_seq: int) -> None:
        """React on every ACK, but commit the baseline only once per flight."""
        scale = self.utilization >= self.target or self._stage >= self.max_stage
        window = self._committed_window
        if scale:
            # At zero load the multiplicative increase reaches line rate.
            if self.utilization > 0:
                window *= self.target / self.utilization
            else:
                window = self.max_rate * self.base_rtt / 8
        # Convert a byte window to bits/s, then apply the same bounds to both.
        rate = 8 * (window + self.ai_bytes) / self.base_rtt
        self.pacing_rate = min(self.max_rate, max(self.min_rate, rate))
        self.cwnd = self.pacing_rate * self.base_rtt / 8
        if ack > self._last_update_seq:
            self._committed_window = self.cwnd
            self._stage = 0 if scale else self._stage + 1
            self._last_update_seq = next_seq
