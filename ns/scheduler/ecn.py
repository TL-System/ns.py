"""Byte-based ECN marking as in Days' executor/src/ecn_ramp.rs."""

from fractions import Fraction

from ns.packet.packet import Packet
from ns.utils.splitmix import mix


class ECNRamp:
    """Mark on admission using the instantaneous waiting depth in bytes.

    The probability rises from zero at kmin towards pmax, then jumps to one
    at kmax. Equal thresholds give a step. Above capacity, drop instead.
    Unlike RFC 3168 §5, Days marks even data whose sender ignores ECN.
    ACKs occupy space but never receive a mark.
    """

    def __init__(
        self, kmin: int, kmax: int, pmax: float | Fraction | str, capacity: int,
        seed: int = 0,
    ) -> None:
        if not 1 <= kmin <= kmax <= capacity:
            raise ValueError("ECN needs 1 <= kmin <= kmax <= capacity in bytes.")
        self.kmin = kmin
        self.kmax = kmax
        self.capacity = capacity
        self.pmax = Fraction(str(pmax))
        if not 0 < self.pmax <= 1:
            raise ValueError("ECN needs 0 < pmax <= 1.")
        if kmin == kmax and self.pmax != 1:
            raise ValueError("An ECN step needs pmax = 1.")
        self.seed = seed

    def mark(self, packet: Packet, depth: float, port: int) -> None:
        """Keep any earlier CE mark and draw only inside the ramp."""
        if packet.ack is not None or depth < self.kmin:
            return
        if depth >= self.kmax:
            packet.ce = True
            return

        uid = packet.packet_id if packet.uid is None else packet.uid
        # Days' ECN_RAMP domain, port origin, sole queue slot, attempt ID.
        draw = mix(self.seed ^ 0x45434E5F52414D50, port, 0, uid)
        span = self.pmax.denominator * (self.kmax - self.kmin)
        bound = self.pmax.numerator * (Fraction(depth) - self.kmin)
        if draw * span < bound * (1 << 64):
            packet.ce = True
