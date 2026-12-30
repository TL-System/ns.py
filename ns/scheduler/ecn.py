"""Byte-based ECN marking as in Days' executor/src/ecn_ramp.rs.

A sender that learns of congestion only when packets are lost slows down late,
after the queue has filled up. With Explicit Congestion Notification (ECN) the
queue instead sets a mark, "congestion experienced" (CE), on packets while there
is still room. The receiver reports the marks back, and the sender slows down.

How likely a mark is depends on the depth d of the queue in bytes:

    probability
          |
        1 |                          +------------
          |                          |
     pmax |                          +
          |                     .
          |                .
        0 +-----------+--------------+------------> d (bytes)
                     kmin           kmax

Between kmin and kmax it is pmax * (d - kmin) / (kmax - kmin). For example,
with kmin = 1000, kmax = 3000 and pmax = 0.5, a depth of 2000 bytes marks one
packet in four.

The draws are pseudo-random numbers from SplitMix64, computed as Days does, so
that the same packets get marked in both simulators (Days is the author's
simulator, written in Rust).
"""

from fractions import Fraction
from itertools import count

from ns.packet.packet import Packet
from ns.utils.splitmix import mix


class ECNRamp:
    """Mark by the instantaneous waiting depth in bytes, by default on admission.

    The probability rises from zero at kmin towards pmax, then jumps to one
    at kmax. Equal thresholds give a step. Above capacity, drop instead.
    Unlike RFC 3168 §5, Days marks even data whose sender ignores ECN.
    ACKs, NACKs and CNPs occupy space but never receive a mark.

    Give each run a new ramp to repeat its draws for the same seed.

    Parameters
    ----------
    kmin: int
        depth in bytes below which nothing is marked.
    kmax: int
        depth in bytes from which everything is marked.
    pmax: float, Fraction or str
        probability approached just below kmax, above 0 and at most 1.
    capacity: int
        most waiting bytes the queue holds.
    seed: int
        chooses the sequence of random draws. Defaults to 0.
    mark_at: str
        "arrival" (the default) decides when a packet joins the queue, from the
        waiting bytes with this packet. "departure" decides when its transmission
        starts, from the bytes that it leaves behind. The capacity is always
        tested at arrival.
    """

    def __init__(
        self,
        kmin: int,
        kmax: int,
        pmax: float | Fraction | str,
        capacity: int,
        seed: int = 0,
        *,
        mark_at: str = "arrival",
    ) -> None:
        if not 1 <= kmin <= kmax <= capacity:
            raise ValueError("ECN needs 1 <= kmin <= kmax <= capacity in bytes.")

        # Thresholds and capacity, in bytes of waiting packets.
        self.kmin = kmin
        self.kmax = kmax
        self.capacity = capacity

        # An exact fraction: "0.1" means one tenth.
        self.pmax = Fraction(str(pmax))
        if not 0 < self.pmax <= 1:
            raise ValueError("ECN needs 0 < pmax <= 1.")
        if kmin == kmax and self.pmax != 1:
            raise ValueError("An ECN step needs pmax = 1.")
        if mark_at not in ("arrival", "departure"):
            raise ValueError('mark_at must be "arrival" or "departure".')
        self.mark_at = mark_at

        # The seed, and a counter for ports that have no number of their own.
        self.seed = seed
        self._draws = count()

    def mark(self, packet: Packet, depth: float, port: int | None = None, slot: int = 0) -> None:
        """Keep any earlier CE mark and draw only inside the ramp.

        `depth` is in bytes. It includes this packet at arrival, but not at
        departure. `port` is the number of the port's origin, or None, and `slot`
        its place there, for a switch whose ports share one number.

        A numbered port draws by port and transmission ID, as in Days. Any
        other port takes the next number, since its IDs can repeat.
        """

        # Never mark a short queue, or a reply or control packet.
        if depth < self.kmin or packet.ack is not None or packet.is_roce_control:
            return

        # At or above kmax every packet is marked, without a draw.
        if depth >= self.kmax:
            packet.ce = True
            return

        # Choose what identifies this draw.
        number = packet.uid
        if port is None or number is None:
            port, slot, number = 0, 0, next(self._draws)

        # Days' ECN_RAMP domain, number and slot of the port origin, attempt ID.
        # The constant spells "ECN_RAMP" in ASCII.
        draw = mix(self.seed ^ 0x45434E5F52414D50, port, slot, number)

        # Mark if draw / 2**64, a number in [0, 1), is below the probability.
        # Both sides are multiplied out to whole numbers and fractions, so the
        # comparison is exact.
        span = self.pmax.denominator * (self.kmax - self.kmin)
        bound = self.pmax.numerator * (Fraction(depth) - self.kmin)
        if draw * span < bound * (1 << 64):
            packet.ce = True
