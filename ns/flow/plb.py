"""PLB, protective load balancing: move a flow whose path stays congested.

ECMP (equal-cost multipath) hashes a flow onto one of several equal paths and leaves it there. When two
large flows land on the same path, both stay slow although other paths are idle. PLB lets the sender
notice this and move. Each packet of the flow carries a "flow label", a number that the switches
include in their hash. A new label means a new hash, and so most likely another path.

The sender works in rounds. A round lasts until as many packets are acknowledged as the congestion
window holds, about one round-trip time. A round is congested if at least half of its packets (a
setting) came back with a long delay. After five congested rounds in a row (a setting) the flow takes
a new label. One clean round starts the count again.

This follows `ComputePlb` in the Falcon Networking Transport Protocol Specification 1.2.0 (Open Compute
Project), §10.4. The delay, its target and the window are those of Swift, see `ns.flow.swift`. PLB only
reads them. `ns.packet.swift.SwiftRoCE` takes a `PLB` as `plb=`, and the labels come from
`Network.route_by_label`. Falcon refers to the paper by Qureshi et al., "PLB: Congestion Signals are
Simple and Effective for Network Load Balancing" (SIGCOMM 2022), which has a few other rules: it also
moves a flow after a timeout, and it moves an idle flow sooner. Falcon does neither, and nor does this
class.
"""

from ns.flow.swift import Q16, _q16

_MAX_U32 = (1 << 32) - 1


class PLB:
    """Decide after each ACK whether the flow moves. Use a new one for each flow.

    The two fractions are kept as Q16 integers (counts of 1 / 65536), and each comparison is
    multiplied out, so nothing is rounded after the constructor.

    Falcon names no default values. These are the ones of Isekai, the Falcon simulator of its authors.

    Parameters
    ----------
    target_multiplier: float or str
        an ACK is congested if the smoothed delay is above this many times the target delay.
        Defaults to 1.01.
    congestion_threshold: float or str
        a round is congested if at least this fraction of its packets is. Above 0 and at most 1.
        Defaults to 0.5.
    attempt_threshold: int
        congested rounds in a row that move the flow. Defaults to 5.
    """

    def __init__(
        self,
        *,
        target_multiplier: float | str = 1.01,
        congestion_threshold: float | str = 0.5,
        attempt_threshold: int = 5,
    ) -> None:
        # The parameters of Falcon's Table 19.
        self.target_multiplier_q16 = _q16(target_multiplier)
        self.congestion_threshold_q16 = _q16(congestion_threshold)
        self.attempt_threshold = attempt_threshold

        # Zero would make every round congested or move the flow in every round, and no round
        # could reach a threshold above one. Falcon stores the other two in 32 bits.
        if not 1 <= self.target_multiplier_q16 <= _MAX_U32:
            raise ValueError(
                f"PLB target_multiplier must be above 0 and below 65536, got {target_multiplier}."
            )
        if not 1 <= self.congestion_threshold_q16 <= Q16:
            raise ValueError(
                f"PLB congestion_threshold must be above 0 and at most 1, got {congestion_threshold}."
            )
        if type(attempt_threshold) is not int or not 1 <= attempt_threshold <= _MAX_U32:
            raise ValueError(
                f"PLB attempt_threshold must be a positive integer of 32 bits, got {attempt_threshold}."
            )

        # The state of Falcon's Table 22: the acknowledged packets of this round, those of them
        # that saw congestion, and the congested rounds in a row.
        self.acked = self.congested = self.congested_rounds = 0

        # How often the flow has moved. This number chooses the label.
        self.moves = 0

        # Set by the SwiftRoCE sender that takes this object: one per flow.
        self._bound = False

    def is_congested(self, delay_ns: int, target_ns: int) -> bool:
        """Say whether an ACK saw congestion. A delay of exactly the bound did not."""
        return delay_ns * Q16 > target_ns * self.target_multiplier_q16

    def on_ack(self, packets: int, delay_ns: int, target_ns: int, window_q16: int) -> bool:
        """Count one ACK, and return True if the flow moves now.

        Parameters
        ----------
        packets: int
            packets that this ACK acknowledges for the first time, possibly none.
        delay_ns: int
            the smoothed delay in ns, with the sample of this ACK.
        target_ns: int
            the target delay in ns, for the window before this ACK.
        window_q16: int
            the congestion window in Q16 packets, before this ACK.
        """

        # Every packet of an ACK counts the same.
        self.acked += packets
        if self.is_congested(delay_ns, target_ns):
            self.congested += packets

        # The round goes on until a whole window is acknowledged.
        if self.acked * Q16 < window_q16:
            return False

        # A share of exactly the threshold is congested ("no less than").
        congested = self.congested * Q16 >= self.acked * self.congestion_threshold_q16
        self.acked = self.congested = 0

        # A clean round breaks the row.
        if not congested:
            self.congested_rounds = 0
            return False

        # A long enough row moves the flow, and the count starts again on the new path.
        self.congested_rounds += 1
        if self.congested_rounds < self.attempt_threshold:
            return False
        self.congested_rounds = 0
        self.moves += 1
        return True
