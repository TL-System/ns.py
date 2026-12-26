"""DCTCP sender from RFC 8257 §§3.3–3.5, following Days' TCP model.

Days echoes the mark of each arriving packet and cuts once when a marked
observation window closes. Reno controls loss recovery, including the ACK
that passes the recovery point. Days uses the integer estimator of §4.2
with a scale of 65536. The transport owns ACK generation and timers.
"""

from ns.flow.cc import LossEvent, TCPReno

DCTCP_SCALE = 1 << 16


class DCTCP(TCPReno):
    """Reno with a reduction based on the marked fraction of a flight.

    Sequence numbers and windows are in bytes, starting at sequence zero.
    Call ``on_ack`` for every ACK and ``on_timeout`` on expiry. The inherited
    legacy ACK callbacks alone provide plain Reno growth without ECN.
    """

    def __init__(
        self,
        mss: int = 512,
        cwnd: int | None = None,
        ssthresh: int = 65535,
        debug: bool = False,
    ) -> None:
        if cwnd is None:
            cwnd = 2 * mss
        super().__init__(mss, cwnd, ssthresh, debug)
        self.alpha_q16 = DCTCP_SCALE
        self.window_end = 0
        self.bytes_acked = self.bytes_marked = 0
        self._last_ack = 0
        self.duplicate_acks = 0
        self.in_fast_recovery = False
        self.recovery_high_sequence = 0

    @property
    def alpha(self) -> float:
        """Estimated fraction of marked bytes."""
        return self.alpha_q16 / DCTCP_SCALE

    def _observe(self, advance: int, ack: int, next_seq: int, ece: bool) -> bool:
        """Return whether this ACK closes a window containing marked bytes."""
        self.bytes_acked += advance
        if ece:
            self.bytes_marked += advance
        if ack <= self.window_end:
            return False

        # The ACK that passes the boundary belongs wholly to the old window.
        marked = self.bytes_marked
        fraction = DCTCP_SCALE * marked // self.bytes_acked
        # Gain 1/16. Flush values too small to decay, then floor each term.
        base = self.alpha_q16 if self.alpha_q16 >= 16 else 0
        self.alpha_q16 = min(DCTCP_SCALE, base - base // 16 + fraction // 16)
        self.window_end = next_seq
        self.bytes_acked = self.bytes_marked = 0
        return marked != 0

    def on_ack(self, now_ns: int, ack: int, next_seq: int, ece: bool) -> bool:
        """Process a cumulative ACK before sending more data at ``now_ns``.

        Pass SND.NXT as ``next_seq``. True requests retransmission of the
        first unacknowledged range, on entry to recovery or a partial ACK.
        """
        ack = min(ack, next_seq)
        if ack == self._last_ack and ack < next_seq:
            return self._duplicate(now_ns, next_seq)
        if ack <= self._last_ack:
            return False

        newly_acked = ack - self._last_ack
        marked_window = self._observe(newly_acked, ack, next_seq, ece)
        self._last_ack = ack
        self.duplicate_acks = 0
        high = self.recovery_high_sequence
        if self.in_fast_recovery:
            if ack < high:
                self.partial_ack_received(newly_acked, now_ns)
            else:
                self.dupack_over()
                self.in_fast_recovery = False
        elif marked_window and not high:
            factor = 2 * DCTCP_SCALE - self.alpha_q16
            self.cwnd = max(self.mss, self.cwnd * factor // (2 * DCTCP_SCALE))
            self.ssthresh = self.cwnd
            self.ca_credit = 0
        elif high or not ece:
            super().ack_received_bytes(newly_acked, None, now_ns)

        # Equality ends fast recovery, but the guard survives until a later ACK.
        if ack > high:
            self.recovery_high_sequence = 0
        return ack < high

    def _duplicate(self, now_ns: int, next_seq: int) -> bool:
        self.duplicate_acks += 1
        if self.in_fast_recovery:
            self.more_dupacks_received()
        elif self.duplicate_acks == 3 and not self.recovery_high_sequence:
            self.set_before_control(now_ns, next_seq - self._last_ack)
            self.consecutive_dupacks_received()
            self.in_fast_recovery = True
            self.recovery_high_sequence = next_seq
            return True
        return False

    def partial_ack_received(
        self, acknowledged_bytes: int, current_time: float,
    ) -> None:
        """Deflate by the advance, restoring one MSS for a full segment."""
        debit = acknowledged_bytes
        if debit >= self.mss:
            debit -= self.mss
        self.cwnd = max(self.mss, self.cwnd - debit)

    def _ssthresh_after_loss(self, flight_size: float, event: LossEvent) -> int:
        """Days halves outstanding bytes with integer truncation."""
        return max(2 * self.mss, int(flight_size) // 2)

    def on_timeout(self, now_ns: int, next_seq: int) -> None:
        """Enter Reno slow start without resetting the ECN observation."""
        self.set_before_control(now_ns, next_seq - self._last_ack)
        self.timer_expired()
        self.duplicate_acks = 0
        self.in_fast_recovery = False
        self.recovery_high_sequence = next_seq
