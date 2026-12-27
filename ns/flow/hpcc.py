"""HPCC, Li et al., SIGCOMM 2019, §3.2 Algorithm 1 (aggregate window).

HPCC (High Precision Congestion Control) is congestion control for data center
networks. Instead of guessing from losses or marks, the sender is told how busy
each link is: every switch writes a "stamp" into each passing data packet
(in-band network telemetry, INT), and the ACK brings the stamps back.

**What it measures.** For each link, the "utilization" U:

    U = queue / (B * T) + txRate / B

`queue` is the bytes waiting at the link, `B` the link's rate, `T` the base RTT
(round-trip time with empty queues), and `txRate` the rate at which the link
sent, from two stamps. `B * T` is the bytes that fit "in the pipe". U = 1 means
a fully used link without a queue, more means that a queue has built up. The
sender follows the busiest link of its path.

**What it aims at.** U equal to a target a little below 1 (95% by default), so
that links are well used and queues stay almost empty.

**How it acts.** It limits the bytes in flight with a window W. If U is above
the target, W is scaled by target / U, which removes the excess at once. A small
additive step is always added, so that flows come to share a link fairly. It
then paces its packets at W / T.

Days starts utilization at one, measures it in Q32.32 (an integer that counts
units of 1 / 2^32, so every run computes the same values) and defaults the
additive step to one MTU (maximum transmission unit, the payload of a full
packet). It bounds the window before converting it to a pacing rate. ACKs and
NACKs both carry telemetry, including old ACKs while the flow is active. The
transport supplies the stamps and paces packets.
"""

from collections.abc import Sequence

# The integer that stands for a utilization of 1.
Q32_ONE = 1 << 32

# Convert bytes/ns to bits/s.
BITS_PER_BYTE_NS = 8 * 1_000_000_000

# One stamp: waiting bytes, dequeue time in ns, bytes sent, bits/s, optional link ID. "Bytes sent"
# is a running count of all the link has sent before this packet.
type Hop = tuple[int, int, int, int] | tuple[int, int, int, int, int]


class HPCC:
    """Control a byte window (``cwnd``) and a ``pacing_rate`` in bits/s.

    ``base_rtt_ns`` is the unloaded round trip in ns, ``max_rate`` the host link
    rate. Set ``total_bytes`` to skip the completing ACK and later feedback.
    Set ``min_rate`` on links below 100 Mbit/s, or the window cannot shrink.
    On a RoCE sender, the flow supplies the size and MTU. Each switch adds
    ``int_bytes_per_hop`` to the wire size of both data and feedback.

    Parameters
    ----------
    base_rtt_ns: int
        the round-trip time of an empty network in ns, positive.
    max_rate: float
        the highest pacing rate in bits/s, a positive whole number.
    mtu: int
        payload bytes of a full packet, used for the default `ai_bytes`.
        Defaults to 1000.
    target_ppm: int
        target utilization in parts per million, 1 to 1000000. Defaults to
        950,000, which is 95%.
    ai_bytes: int or None
        additive step of the window in bytes. Defaults to None, one MTU.
    max_stage: int
        how many reference updates in a row may only add, before one also
        scales by the utilization. Defaults to 5.
    min_rate: int or None
        lowest pacing rate in bits/s. Defaults to None, the smaller of
        100 Mbit/s and `max_rate`.
    total_bytes: int or None
        the flow size in bytes. Defaults to None, unknown.
    int_bytes_per_hop: int
        size of one switch's stamp in bytes. Defaults to 0.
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
        int_bytes_per_hop: int = 0,
    ) -> None:
        # Check the settings.
        for name, value in (
            ("base_rtt_ns", base_rtt_ns),
            ("max_stage", max_stage),
            ("ai_bytes", mtu if ai_bytes is None else ai_bytes),
        ):
            if type(value) is not int or value <= 0:
                raise ValueError(f"HPCC {name} must be a positive integer.")
        if type(target_ppm) is not int or not 1 <= target_ppm <= 1_000_000:
            raise ValueError("HPCC target_ppm must be an integer from 1 to 1000000.")
        if type(int_bytes_per_hop) is not int or int_bytes_per_hop < 0:
            raise ValueError("int_bytes_per_hop must be a nonnegative integer.")
        if not max_rate.is_integer() or max_rate <= 0:
            raise ValueError("HPCC max_rate must be a positive whole number of bits/s.")

        # The default floor cannot exceed the top rate.
        if min_rate is None:
            min_rate = min(100_000_000, int(max_rate))
        if not min_rate.is_integer() or not 0 < min_rate <= max_rate:
            raise ValueError("HPCC needs whole rates with 0 < min_rate <= max_rate.")

        # The base RTT in ns, the rate limits in bits/s and the stamp size.
        self.base_rtt_ns = base_rtt_ns
        self.max_rate = int(max_rate)
        self.min_rate = int(min_rate)
        self.int_bytes_per_hop = int_bytes_per_hop

        # The target utilization in Q32, the additive step in bytes (`bind`
        # replaces a default one with the flow's MTU) and the stage limit.
        self.target_q32 = target_ppm * Q32_ONE // 1_000_000
        self._use_mtu = ai_bytes is None
        self.ai_bytes = mtu if ai_bytes is None else ai_bytes
        self.max_stage = max_stage

        # The flow size in bytes, and whether a sender has taken this controller.
        self.total_bytes = total_bytes
        self._bound = False

        # Bandwidth-delay products in whole bytes.
        self.min_window = max(1, self.min_rate * base_rtt_ns // BITS_PER_BYTE_NS)
        self.max_window = self.max_rate * base_rtt_ns // BITS_PER_BYTE_NS
        if not self.max_window:
            raise ValueError("HPCC needs a base RTT window of at least one byte.")

        # `cwnd` is the window in force. `reference_window_bytes` is the base
        # that each update computes from, changed once per round trip.
        self.cwnd = self.reference_window_bytes = self.max_window

        # The smoothed utilization of the busiest link, in Q32.
        self.smoothed_u_q32 = Q32_ONE

        # `inc_stage`: reference updates in a row that only added.
        # `last_update_seq`: an ACK beyond this byte ends the round trip.
        # `snd_una`: the first unacknowledged byte.
        self.inc_stage = self.last_update_seq = self.snd_una = 0

        # The stamps of the previous reply, to measure each link's rate.
        self._previous: list[Hop] = []

    def bind(self, mtu: int, size: int) -> None:
        """Take the payload MTU and final byte offset from one RoCE flow."""
        if self._bound:
            raise ValueError("Use a fresh HPCC controller for each flow.")
        if self.total_bytes is not None and self.total_bytes != size:
            raise ValueError("HPCC total_bytes must match the flow size.")
        self._bound = True
        self.total_bytes = size
        if self._use_mtu:
            self.ai_bytes = mtu

    @property
    def utilization(self) -> float:
        """Smoothed peak load as a fraction of link capacity."""
        return self.smoothed_u_q32 / Q32_ONE

    @property
    def pacing_rate(self) -> int:
        """Spread one byte window over the base RTT, within the rate limits."""

        # bytes per ns, times 8e9, gives bits/s.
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

        `ack` is the first byte not yet acknowledged and `next_seq` the next byte
        that the sender will send.

        Supply (queue bytes after dequeue, time in ns, transmitted bytes
        before this packet, bits/s) per hop. Append a link ID if paths change.
        """

        # Follow the sender's offsets: a NACK rewinds `next_seq`, and an ACK can
        # move past a rewound one.
        if ack > self.snd_una or (nack and ack == self.snd_una):
            self.snd_una = ack
            next_seq = ack if nack else max(ack, next_seq)

        # A finished flow, or a reply without stamps, leaves window and rate alone.
        if self.total_bytes is not None and self.snd_una >= self.total_bytes:
            return
        if not hops:
            return

        # The very first stamps: the data now in flight left with the initial
        # window, so the first round trip ends when it is acknowledged.
        if not self._previous and ack > self.last_update_seq:
            self.last_update_seq = max(self.last_update_seq, next_seq)

        # A rate needs two stamps. With nothing to compare to, or a path of
        # another length, only remember these.
        if len(hops) != len(self._previous):
            self._previous = list(hops)
            return

        # Compare only the same link in the same position. A backward
        # counter invalidates the entire sample, so commit history last.
        history = list(hops)

        # The highest utilization found (Q32), and the time in ns that it covers.
        peak = -1
        weight = 0

        for i, old in enumerate(self._previous):
            hop = hops[i]

            # Another link ID in this position: just remember the new one.
            if old[4:] != hop[4:]:
                continue
            old_queue, old_time, old_sent = old[:3]
            queue, timestamp, sent, rate = hop[:4]
            elapsed = timestamp - old_time

            # A stamp older than the remembered one, as from a reordered reply.
            if elapsed < 0 or sent < old_sent:
                return

            # No time has passed, so there is no rate. Keep the old stamp as the
            # start of the next interval.
            if elapsed == 0:
                history[i] = old
                continue

            # U = queue / (B * T) + txRate / B, both terms dimensionless:
            #   queue term: bytes * 8e9 / (bits/s * ns of base RTT);
            #   rate term:  bytes sent * 8e9 / (bits/s * ns elapsed).
            # The smaller of the two queue lengths ignores a queue that did not
            # last from one stamp to the other.
            # Floor the persistent queue and transmit terms independently.
            scale = BITS_PER_BYTE_NS * Q32_ONE
            load = min(old_queue, queue) * scale // (rate * self.base_rtt_ns)
            load += (sent - old_sent) * scale // (rate * elapsed)

            # The busiest link counts, the first of equal ones.
            if load > peak:
                peak = load
                weight = min(elapsed, self.base_rtt_ns)
        self._previous = history

        # No link could be measured.
        if peak < 0:
            return

        # Smooth: U = (1 - w / T) * U + (w / T) * peak, where w is the interval in
        # ns, at most T. A sample that covers a whole RTT replaces U.
        kept = (self.base_rtt_ns - weight) * self.smoothed_u_q32
        self.smoothed_u_q32 = (kept + weight * peak) // self.base_rtt_ns
        self._update_window(ack, next_seq)

    def _update_window(self, ack: int, next_seq: int) -> None:
        """React on every sample, committing the reference only once per flight.

        A "flight" is what is in the network at one moment, about one RTT of
        data. All its ACKs report the same congestion. Computing each window
        from a fixed reference keeps one cut from being applied over and over.
        """
        load = self.smoothed_u_q32
        window = self.reference_window_bytes
        stage = self.inc_stage + 1

        # Above the target, or after `max_stage` purely additive round trips:
        # W = W_ref * target / U (both in Q32). Otherwise W = W_ref. When U is
        # below the target, this scaling raises W quickly.
        if load >= self.target_q32 or self.inc_stage >= self.max_stage:
            window = window * self.target_q32 // load if load else self.max_window
            stage = 0

        # Add the step in bytes and keep the window within its limits.
        self.cwnd = min(self.max_window, max(self.min_window, window + self.ai_bytes))

        # An ACK for data sent after the last commit: one round trip has passed.
        if ack > self.last_update_seq:
            self.reference_window_bytes = self.cwnd
            self.inc_stage = stage
            self.last_update_seq = max(self.last_update_seq, next_seq)
