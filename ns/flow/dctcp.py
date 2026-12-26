"""DCTCP sender from RFC 8257 §§3.3–3.5, with the Days ACK convention.

The transport supplies one ECE bit per cumulative ACK and handles recovery.
There is no ECN negotiation, delayed ACK logic or CWR processing here. The
estimate and byte window use floating point in place of fixed-point rounding.
"""

from ns.flow.cc import TCPReno


class DCTCP(TCPReno):
    """Reno with a reduction based on the marked fraction of a flight.

    Sequence numbers and windows are in bytes, starting at sequence zero.
    Use ``on_ack`` for every advancing ACK, including recovery ACKs. The
    inherited legacy ACK callbacks provide plain Reno growth without ECN.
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
        if mss <= 0 or cwnd < mss:
            raise ValueError("DCTCP requires cwnd >= mss > 0")
        super().__init__(mss, cwnd, ssthresh, debug)
        self.alpha = 1.0
        self.window_end = 0
        self.bytes_acked = 0
        self.bytes_marked = 0
        self._last_ack = 0

    def on_ack(
        self,
        now: float,
        ack: int,
        next_seq: int,
        ece: bool,
        *,
        in_recovery: bool = False,
    ) -> None:
        """Observe an ACK at ``now`` seconds, before sending any more data.

        ``ack`` and ``next_seq`` are the cumulative ACK and SND.NXT. Set
        ``in_recovery`` when loss recovery owns the window decision. Its
        normal Reno hooks still run, and the ECN estimate keeps tracking.
        """
        if ack <= self._last_ack:
            return
        if ack > next_seq:
            raise ValueError("DCTCP ACK exceeds next_seq")
        acknowledged = ack - self._last_ack
        self._last_ack = ack
        self.flight_size = None
        self.bytes_acked += acknowledged
        if ece:
            self.bytes_marked += acknowledged

        # The ACK that passes the boundary belongs wholly to the old window.
        if ack > self.window_end:
            fraction = self.bytes_marked / self.bytes_acked
            self.alpha += self.gain * (fraction - self.alpha)
            self.window_end = next_seq
            self.bytes_acked = self.bytes_marked = 0
            if fraction > 0 and not in_recovery:
                self.cwnd = max(self.mss, self.cwnd * (1 - self.alpha / 2))
                self.ssthresh = self.cwnd
                self.ca_credit = 0
                return

        if not ece and not in_recovery:
            super().ack_received_bytes(acknowledged, None, now)
