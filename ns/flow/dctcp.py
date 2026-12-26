"""DCTCP sender from RFC 8257 §§3.3–3.5, following Days' TCP model.

Days echoes the mark of each arriving packet and cuts once when a marked
observation window closes. Reno controls loss recovery, including the ACK
that passes the recovery point. Windows and alpha use floats. The transport
owns ECN negotiation, ACK generation, retransmissions and timers.
"""

from ns.flow.cc import TCPReno


class DCTCP(TCPReno):
    """Reno with a reduction based on the marked fraction of a flight.

    Sequence numbers and windows are in bytes, starting at sequence zero.
    Call ``on_ack`` for every ACK and ``on_timeout`` on expiry. The inherited
    legacy ACK callbacks alone provide plain Reno growth without ECN.
    """

    gain = 1 / 16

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
        self.alpha = 1.0
        self.window_end = 0
        self.bytes_acked = self.bytes_marked = 0
        self._last_ack = 0
        self.duplicate_acks = 0
        self.in_fast_recovery = False
        self.recovery_high_sequence = 0

    def _observe(self, advance: int, ack: int, next_seq: int, ece: bool) -> bool:
        """Return whether this ACK closes a window containing marked bytes."""
        self.bytes_acked += advance
        if ece:
            self.bytes_marked += advance
        if ack <= self.window_end:
            return False

        # The ACK that passes the boundary belongs wholly to the old window.
        fraction = self.bytes_marked / self.bytes_acked
        self.alpha += self.gain * (fraction - self.alpha)
        self.window_end = next_seq
        self.bytes_acked = self.bytes_marked = 0
        return fraction > 0

    def on_ack(self, now: float, ack: int, next_seq: int, ece: bool) -> bool:
        """Process a cumulative ACK before sending more data at ``now`` seconds.

        Pass SND.NXT as ``next_seq``. True requests retransmission of the
        first unacknowledged range, on entry to recovery or a partial ACK.
        """
        ack = min(ack, next_seq)
        if ack == self._last_ack and ack < next_seq:
            return self._duplicate(now, next_seq)
        if ack <= self._last_ack:
            return False

        newly_acked = ack - self._last_ack
        marked_window = self._observe(newly_acked, ack, next_seq, ece)
        self._last_ack = ack
        self.duplicate_acks = 0
        high = self.recovery_high_sequence
        if self.in_fast_recovery:
            if ack < high:
                self.partial_ack_received(newly_acked, now)
            else:
                self.dupack_over()
                self.in_fast_recovery = False
        elif marked_window and not high:
            self.cwnd = max(self.mss, self.cwnd * (1 - self.alpha / 2))
            self.ssthresh = self.cwnd
            self.ca_credit = 0
        elif high or not ece:
            super().ack_received_bytes(newly_acked, None, now)

        # Equality ends fast recovery, but the guard survives until a later ACK.
        if ack > high:
            self.recovery_high_sequence = 0
        return ack < high

    def _duplicate(self, now: float, next_seq: int) -> bool:
        self.duplicate_acks += 1
        if self.in_fast_recovery:
            self.more_dupacks_received()
        elif self.duplicate_acks == 3 and not self.recovery_high_sequence:
            self.set_before_control(now, next_seq - self._last_ack)
            self.consecutive_dupacks_received()
            self.in_fast_recovery = True
            self.recovery_high_sequence = next_seq
            return True
        return False

    def partial_ack_received(self, acknowledged_bytes: int, current_time: float) -> None:
        """Deflate by the advance, restoring one MSS for a full segment."""
        debit = acknowledged_bytes
        if debit >= self.mss:
            debit -= self.mss
        self.cwnd = max(self.mss, self.cwnd - debit)

    def on_timeout(self, now: float, next_seq: int) -> None:
        """Enter Reno slow start without resetting the ECN observation."""
        self.set_before_control(now, next_seq - self._last_ack)
        self.timer_expired()
        self.duplicate_acks = 0
        self.in_fast_recovery = False
        self.recovery_high_sequence = next_seq
