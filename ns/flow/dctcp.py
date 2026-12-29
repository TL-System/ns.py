"""DCTCP sender from RFC 8257 §§3.3–3.5, following Days' TCP model.

DCTCP (Data Center TCP) reacts to marks as well as to losses. A switch with a filling queue marks
packets instead of dropping them (ECN, explicit congestion notification), and the receiver echoes
each mark in its ACK (the ECE flag). Plain TCP would treat any mark like a loss and halve its
window. DCTCP instead measures what fraction of the bytes was marked and slows down in proportion.

It looks at one "observation window" at a time: the data that was outstanding when the window began,
about one round trip's worth. When that data is acknowledged, the marked fraction F of the window
updates a moving average, alpha = (15/16) * alpha + (1/16) * F. If the window had any mark, the
congestion window (the bytes that may be in flight) is multiplied by 1 - alpha / 2. So light
congestion costs a little, and a fully marked path halves the window as Reno would. Otherwise the
window grows as in Reno, and losses are handled as in Reno.

Days, a simulator written in Rust, echoes the mark of each arriving packet and cuts once when a
marked observation window closes. Reno controls loss recovery, including the ACK that passes the
recovery point. Days uses the integer estimator of §4.2 with a scale of 65536: the integer
`alpha_q16` stands for alpha_q16 / 65536. The transport, meaning the TCP sender, owns ACK
generation and timers.
"""

from ns.flow.cc import TCPReno

# The integer that stands for alpha = 1 (a marked fraction of 100%).
DCTCP_SCALE = 1 << 16


class DCTCP(TCPReno):
    """Reno with a reduction based on the marked fraction of a flight.

    Sequence numbers and windows are in bytes, starting at sequence zero. A sequence number is the
    position of a byte in the stream. Call ``on_ack`` for every ACK and ``on_timeout`` on expiry.
    This class counts duplicate ACKs and tracks fast recovery itself, so the sender does not call
    the other callbacks of Reno. The inherited legacy ACK callbacks alone provide plain Reno growth
    without ECN.

    Parameters
    ----------
    mss: int
        maximum segment size in bytes. Defaults to 512.
    cwnd: int or None
        initial congestion window in bytes. Defaults to None, which is 2 * mss.
    ssthresh: int
        initial slow-start threshold in bytes. Defaults to 65535.
    debug: bool
        whether to print more verbose debug information. Defaults to False.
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

        # The estimate starts at 1, so that the first marked window halves the congestion window
        # unless unmarked windows have lowered it.
        self.alpha_q16 = DCTCP_SCALE

        # The current observation window: it closes with the first ACK beyond sequence
        # `window_end`, and these are its acknowledged and marked bytes so far.
        self.window_end = 0
        self.bytes_acked = self.bytes_marked = 0

        # The highest cumulative ACK so far, and how often it has been repeated.
        self._last_ack = 0
        self.duplicate_acks = 0

        # Fast recovery, and the sequence number that was next to be sent when a loss was last
        # detected. Until an ACK passes it, there is no new fast retransmit and no cut for marks.
        # Zero means no such guard.
        self.in_fast_recovery = False
        self.recovery_high_sequence = 0

    @property
    def alpha(self) -> float:
        """Estimated fraction of marked bytes."""
        return self.alpha_q16 / DCTCP_SCALE

    def _observe(self, advance: int, ack: int, next_seq: int, ece: bool) -> bool:
        """Return whether this ACK closes a window containing marked bytes.

        `advance` is the number of bytes the ACK newly acknowledges. All of them count as marked
        if the ACK echoes a mark (`ece`).
        """
        self.bytes_acked += advance
        if ece:
            self.bytes_marked += advance

        # Not past the end yet: keep collecting.
        if ack <= self.window_end:
            return False

        # The ACK that passes the boundary belongs wholly to the old window.
        marked = self.bytes_marked
        fraction = DCTCP_SCALE * marked // self.bytes_acked

        # Gain 1/16. Flush values too small to decay, then floor each term.
        base = self.alpha_q16 if self.alpha_q16 >= 16 else 0
        self.alpha_q16 = min(DCTCP_SCALE, base - base // 16 + fraction // 16)

        # The next window ends with the data sent by now.
        self.window_end = next_seq
        self.bytes_acked = self.bytes_marked = 0
        return marked != 0

    def on_ack(self, now_ns: int, ack: int, next_seq: int, ece: bool) -> bool:
        """Process a cumulative ACK before sending more data at ``now_ns``.

        `ack` is the sequence number of the first byte the receiver is still missing, and `ece`
        whether it echoes a mark. Pass SND.NXT, the sequence number of the next new byte to send,
        as ``next_seq``. True requests retransmission of the first unacknowledged range, on entry
        to recovery or a partial ACK.
        """
        ack = min(ack, next_seq)

        # The same ACK again while data is outstanding is a duplicate. It takes no part in the
        # measurement, as it acknowledges no new bytes.
        if ack == self._last_ack and ack < next_seq:
            return self._duplicate(now_ns, next_seq)

        # An old ACK, or nothing outstanding.
        if ack <= self._last_ack:
            return False

        # Count the new bytes, and see whether an observation window closes.
        newly_acked = ack - self._last_ack
        marked_window = self._observe(newly_acked, ack, next_seq, ece)
        self._last_ack = ack
        self.duplicate_acks = 0

        # Then choose one reaction of the congestion window.
        high = self.recovery_high_sequence
        if self.in_fast_recovery:
            if ack < high:
                self.partial_ack_received(newly_acked, now_ns)
            else:
                self.dupack_over()
                self.in_fast_recovery = False
        elif marked_window and not high:
            # The DCTCP cut: cwnd * (1 - alpha / 2), rounded down, at least one segment. Making it
            # the threshold too ends slow start.
            factor = 2 * DCTCP_SCALE - self.alpha_q16
            self.cwnd = max(self.mss, self.cwnd * factor // (2 * DCTCP_SCALE))
            self.ssthresh = self.cwnd
            self.ca_credit = 0
        elif high or not ece:
            # Reno growth. An ACK that echoes a mark does not grow the window, except while the
            # guard of a loss is up. Reno ignores the time, which is in ns here.
            super().ack_received_bytes(newly_acked, None, now_ns)

        # Equality ends fast recovery, but the guard survives until a later ACK.
        if ack > high:
            self.recovery_high_sequence = 0

        # Below the guard, the ACK leaves a hole: ask for it to be sent again.
        return ack < high

    def _duplicate(self, now_ns: int, next_seq: int) -> bool:
        """Handle a duplicate ACK. Return True if it triggers a fast retransmit."""
        self.duplicate_acks += 1
        if self.in_fast_recovery:
            self.more_dupacks_received()
        elif self.duplicate_acks == 3 and not self.recovery_high_sequence:
            # A cut for marks may already have shrunk the window. Reno halves at most that window.
            self.set_before_control(now_ns, next_seq - self._last_ack)
            self.consecutive_dupacks_received()
            self.in_fast_recovery = True
            self.recovery_high_sequence = next_seq
            return True

        return False

    def on_timeout(self, now_ns: int, next_seq: int) -> None:
        """Enter Reno slow start without resetting the ECN observation."""
        self.set_before_control(now_ns, next_seq - self._last_ack)
        if self.in_fast_recovery or self._last_ack < self.recovery_high_sequence:
            self.retransmission_lost(self.in_fast_recovery)
        self.timer_expired()

        # End any fast recovery, and set the guard at the data sent so far.
        self.duplicate_acks = 0
        self.in_fast_recovery = False
        self.recovery_high_sequence = next_seq
