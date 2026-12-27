"""HPCC, Li et al., SIGCOMM 2019, §3.2 Algorithm 1 (aggregate window).

Days starts utilization at one, measures it in Q32.32 and defaults the
additive step to one MTU. It bounds the window before converting it to a
pacing rate. ACKs and NACKs both carry telemetry, including old ACKs while
the flow is active. The transport supplies the stamps and paces packets.
"""

from collections.abc import Sequence

Q32_ONE = 1 << 32
# Convert bytes/ns to bits/s.
BITS_PER_BYTE_NS = 8 * 1_000_000_000

# Waiting bytes, dequeue time in ns, bytes sent, bits/s, optional link ID.
type Hop = tuple[int, int, int, int] | tuple[int, int, int, int, int]


class HPCC:
    """Control a byte window (``cwnd``) and a ``pacing_rate`` in bits/s.

    ``base_rtt_ns`` is the unloaded round trip in ns, ``max_rate`` the host link
    rate. Set ``total_bytes`` to skip the completing ACK and later feedback.
    Set ``min_rate`` on links below 100 Mbit/s, or the window cannot shrink.
    """

    def __init__(
        self,
        base_rtt_ns: int,
        max_rate: float,
        *,
        mtu: int = 1000,
        target_ppm: int = 950_000,
        ai_bytes: int | None = None,
        max_stage: int = 5,
        min_rate: int | None = None,
        total_bytes: int | None = None,
    ) -> None:
        self.base_rtt_ns = base_rtt_ns
        self.max_rate = int(max_rate)
        self.min_rate = (
            min(100_000_000, self.max_rate) if min_rate is None else min_rate
        )
        self.target_q32 = target_ppm * Q32_ONE // 1_000_000
        self.ai_bytes = mtu if ai_bytes is None else ai_bytes
        self.max_stage = max_stage
        self.total_bytes = total_bytes

        # Bandwidth-delay products in whole bytes.
        self.min_window = max(1, self.min_rate * base_rtt_ns // BITS_PER_BYTE_NS)
        self.max_window = self.max_rate * base_rtt_ns // BITS_PER_BYTE_NS
        self.cwnd = self.reference_window_bytes = self.max_window
        self.smoothed_u_q32 = Q32_ONE
        self.inc_stage = self.last_update_seq = self.snd_una = 0
        self._previous: list[Hop] = []

    @property
    def utilization(self) -> float:
        """Smoothed peak load as a fraction of link capacity."""
        return self.smoothed_u_q32 / Q32_ONE

    @property
    def pacing_rate(self) -> int:
        """Spread one byte window over the base RTT, within the rate limits."""
        rate = self.cwnd * BITS_PER_BYTE_NS // self.base_rtt_ns
        return min(self.max_rate, max(self.min_rate, rate))

    def on_ack(
        self,
        ack: int,
        next_seq: int,
        hops: Sequence[Hop],
        *,
        nack: bool = False,
    ) -> None:
        """Read a cumulative ACK or NACK. Sequences are bytes.

        Supply (queue bytes after dequeue, time in ns, transmitted bytes
        before this packet, bits/s) per hop. Append a link ID if paths change.
        """
        if ack > self.snd_una or (nack and ack == self.snd_una):
            self.snd_una = ack
            next_seq = ack if nack else max(ack, next_seq)
        if self.total_bytes is not None and self.snd_una >= self.total_bytes:
            return
        if not hops:
            return
        if not self._previous and ack > self.last_update_seq:
            self.last_update_seq = max(self.last_update_seq, next_seq)
        if len(hops) != len(self._previous):
            self._previous = list(hops)
            return

        # Compare only the same link in the same position. A backward
        # counter invalidates the entire sample, so commit history last.
        history = list(hops)
        peak = -1
        weight = 0
        for i, old in enumerate(self._previous):
            hop = hops[i]
            if old[4:] != hop[4:]:
                continue
            old_queue, old_time, old_sent = old[:3]
            queue, timestamp, sent, rate = hop[:4]
            elapsed = timestamp - old_time
            if elapsed < 0 or sent < old_sent:
                return
            if elapsed == 0:
                history[i] = old
                continue
            # Floor the persistent queue and transmit terms independently.
            scale = BITS_PER_BYTE_NS * Q32_ONE
            load = min(old_queue, queue) * scale // (rate * self.base_rtt_ns)
            load += (sent - old_sent) * scale // (rate * elapsed)
            if load > peak:
                peak = load
                weight = min(elapsed, self.base_rtt_ns)
        self._previous = history
        if peak < 0:
            return
        kept = (self.base_rtt_ns - weight) * self.smoothed_u_q32
        self.smoothed_u_q32 = (kept + weight * peak) // self.base_rtt_ns
        self._update_window(ack, next_seq)

    def _update_window(self, ack: int, next_seq: int) -> None:
        """React on every sample, committing the reference only once per flight."""
        load = self.smoothed_u_q32
        window = self.reference_window_bytes
        stage = self.inc_stage + 1
        if load >= self.target_q32 or self.inc_stage >= self.max_stage:
            window = window * self.target_q32 // load if load else self.max_window
            stage = 0
        self.cwnd = min(self.max_window, max(self.min_window, window + self.ai_bytes))
        if ack > self.last_update_seq:
            self.reference_window_bytes = self.cwnd
            self.inc_stage = stage
            self.last_update_seq = max(self.last_update_seq, next_seq)
