"""Swift, Kumar et al., SIGCOMM 2020, Algorithm 1 and §3.5.

Swift is congestion control for data center networks that reads congestion from
delay. `ns.packet.swift.SwiftRoCE` supplies the samples and enforces the window.

**What it measures.** The "fabric delay" of each acknowledged packet: the RTT
(round-trip time) without the time the receiver took to answer, so what is left
is the network's part. It also gets the "NIC level", how full the buffer of the
receiving network card (NIC) is.

**What it aims at.** A target delay, and a target NIC level. Below the target a
window grows by a fixed step per round trip ("additive increase"). Above it, the
window shrinks by a fraction that grows with the excess ("multiplicative
decrease"), normally at most once per round trip. There are two windows, one for the
network ("fabric") and one for the receiver ("NIC"), and the smaller one rules.

Windows count packets and may be fractions. A window of 0.5 means one packet
every two round trips, which the sender achieves by leaving a gap between
packets.

Days follows Falcon v1.2 §10 for the sender. (Falcon is a hardware transport
specification.) It smooths fabric delay, grows at target equality and uses the
NIC buffer level for the second window. It applies the paper's
inverse-square-root scaling through a 130-entry table: flows with small windows
get a higher target delay. Windows and gains use Q16.16 (an integer that counts
units of 1 / 65536, so every run computes the same values), and gaps round up to
ns. The transport measures delays, detects loss and enforces the gap.
"""

from fractions import Fraction
from math import isqrt
from typing import Literal

# The integer that stands for 1, for windows in packets and for gains.
Q16 = 1 << 16

# The direction of the last change of the NIC window.
INCREASE, DECREASE = 0, 1


def _q16(value: float | str) -> int:
    """Round a decimal configuration value to nearest, ties to even."""
    return round(Fraction(str(value)) * Q16)


def _scale_table(low: int, high: int, extra_ns: int) -> tuple[int, ...]:
    """Tabulate the inverse-square-root delay adder in whole ns.

    The adder is extra delay allowed on top of the target. It depends on the
    window w (here in Q16, from `low` to `high`):

        extra_ns * (1/sqrt(w) - 1/sqrt(high)) / (1/sqrt(low) - 1/sqrt(high))

    so it is `extra_ns` at the smallest window and 0 at the largest. Many flows
    on one link mean small windows, and each then tolerates a longer queue.
    """

    # No scaling asked for, or only one possible window.
    if not extra_ns or low == high:
        return (0,) * 130

    # Keep 16 extra fractional bits in each square root.
    lo, hi = isqrt(low << 32), isqrt(high << 32)

    def adder(window: int) -> int:
        # The formula above, rearranged into one division of integers.
        if window <= low:
            return extra_ns
        if window >= high:
            return 0
        root = isqrt(window << 32)
        return extra_ns * lo * (hi - root) // (root * (hi - lo))

    # Four bins per power of two, plus the two exact endpoints. Below
    # four quanta the bins repeat the only available integer windows.
    windows = [low, 1, 1, 1, 1, 2, 3, 3, 3]
    for exponent in range(2, 32):
        windows.extend(m << (exponent - 2) for m in range(4, 8))
    windows.append(high)
    return tuple(adder(w) for w in windows)


class Swift:
    """Control fabric and NIC windows in packets. All times are in ns.

    Each forward hop adds ``hop_ns`` to the base target. Small windows get up
    to ``flow_scale_ns`` extra ns. Set ``total_bytes`` to recognize the final ACK.
    A SwiftRoCE sender supplies the flow size, MTU and minimum timeout.
    Each forward link, including the first host link, counts as one hop.

    Call `on_ack` for each ACK or NACK and `on_timeout` for each timeout, then
    read `allowed_packets`, `gap` and `rto_ns`.

    Parameters
    ----------
    mtu: int
        payload bytes of one packet. Defaults to 1000. A SwiftRoCE sender puts
        its own `mtu` here.
    total_bytes: int or None
        the flow size in bytes. Defaults to None, unknown.
    base_target_ns: int
        target fabric delay before hops and scaling, in ns. Defaults to 25000.
    hops: int
        forward links of the path. Defaults to 0. A SwiftRoCE sender that knows
        the path counts them itself, and otherwise takes 0 as one link.
    hop_ns: int
        added to the target for each hop, in ns. Defaults to 1000.
    flow_scale_ns: int
        most extra target delay for a small window, in ns. Defaults to 0, no
        scaling.
    min_cwnd: float or str
        smallest window in packets. Defaults to 0.001.
    max_cwnd: int
        largest window in packets. Defaults to 1000.
    initial_cwnd: float or str
        first value of both windows in packets. Defaults to 1.
    ai: float or str
        additive increase in packets. Defaults to 1.
    beta: float or str
        gain of the delay-based cut. Defaults to 0.8.
    max_cut: float or str
        largest fraction that one cut removes, also the cut for a loss.
        Defaults to 0.5.
    ema_alpha: float or str
        weight of a new sample in the smoothed delay and RTT. Defaults to 0.25.
    rx_target: int
        target NIC level, on the scale 0–31. Defaults to 16.
    min_rto_ns: int
        smallest retransmission timeout in ns. Defaults to 0. A SwiftRoCE
        sender puts its own `rto` here.
    """

    def __init__(
        self,
        *,
        mtu: int = 1000,
        total_bytes: int | None = None,
        base_target_ns: int = 25000,
        hops: int = 0,
        hop_ns: int = 1000,
        flow_scale_ns: int = 0,
        min_cwnd: float | str = 0.001,
        max_cwnd: int = 1000,
        initial_cwnd: float | str = 1,
        ai: float | str = 1,
        beta: float | str = 0.8,
        max_cut: float | str = 0.5,
        ema_alpha: float | str = 0.25,
        rx_target: int = 16,
        min_rto_ns: int = 0,
    ) -> None:
        # The flow in bytes: packet payload, size and first unacknowledged byte.
        self.mtu = mtu
        self.total_bytes = total_bytes
        self.snd_una = 0

        # Set by the SwiftRoCE sender that takes this controller: one per flow.
        self._bound = False

        # Window limits and gains, all in Q16. The NIC target is a level.
        self.min_cwnd_q16 = _q16(min_cwnd)
        self.max_cwnd_q16 = max_cwnd * Q16
        self.ai_q16 = _q16(ai)
        self.beta_q16 = _q16(beta)
        self.max_cut_q16 = _q16(max_cut)
        self.ema_q16 = _q16(ema_alpha)
        self.rx_target = rx_target

        # Check after rounding. A tiny positive window can round down to zero
        # and would make the gap infinite.
        initial = _q16(initial_cwnd)

        # The window limits, with 65536 packets as the most that Days accepts.
        if type(max_cwnd) is not int or not 1 <= max_cwnd <= 65536:
            raise ValueError(f"Swift max_cwnd must be an integer from 1 to 65536, got {max_cwnd}.")
        if not 0 < self.min_cwnd_q16 <= initial <= self.max_cwnd_q16:
            raise ValueError(
                f"Swift needs 0 < min_cwnd ({min_cwnd}) <= initial_cwnd ({initial_cwnd}) "
                f"<= max_cwnd ({max_cwnd}) after Q16 rounding."
            )

        # The gains. A cut of the whole window (max_cut = 1) is not allowed.
        if not 0 < self.ai_q16 <= self.max_cwnd_q16:
            raise ValueError(f"Swift ai must be positive and at most {max_cwnd}, got {ai}.")
        if not 0 <= self.beta_q16 <= Q16 or not 0 <= self.max_cut_q16 < Q16:
            raise ValueError(f"Need 0 <= beta ({beta}) <= 1 and 0 <= max_cut ({max_cut}) < 1.")
        if not 0 < self.ema_q16 <= Q16:
            raise ValueError(f"Swift needs 0 < ema_alpha <= 1, got {ema_alpha}.")

        # A level is at most 31, and no level is below a target of 0.
        if type(rx_target) is not int or not 1 <= rx_target <= 31:
            raise ValueError(f"Swift rx_target must be an integer from 1 to 31, got {rx_target}.")

        # The target delay of this path in ns, and the table of adders.
        path = base_target_ns, hops, hop_ns, flow_scale_ns

        # All four are whole numbers, and the times are in whole ns.
        if any(type(value) is not int or value < 0 for value in path):
            raise ValueError(
                f"base_target_ns, hops, hop_ns, flow_scale_ns need integers >= 0. Got {path}."
            )

        # Scaling depends on where the window is between its limits. With one
        # possible window it would silently add nothing, so refuse it.
        if flow_scale_ns and self.min_cwnd_q16 == self.max_cwnd_q16:
            raise ValueError("Swift flow_scale_ns needs min_cwnd below max_cwnd.")
        self.base_target_ns = base_target_ns
        self.hops = hops
        self.hop_ns = hop_ns
        self.scale_table = _scale_table(self.min_cwnd_q16, self.max_cwnd_q16, flow_scale_ns)

        # The two windows in Q16 packets, and which way the NIC one last went.
        self.fcwnd_q16 = self.ncwnd_q16 = initial
        self.min_ncwnd_q16 = self.min_cwnd_q16  # Falcon has another one.
        self.ncwnd_direction = INCREASE

        # The times in ns that guard "one cut per round trip", one per window.
        self.fabric_marker_ns = self.nic_marker_ns = 0

        # Moving averages in ns, and whether there is a first sample yet.
        self.smoothed_rtt_ns = self.smoothed_delay_ns = 0
        self.has_sample = False

        # `gap`: ns between packets when the window is below one, else 0.
        # `retransmit_count`: timeouts in a row.
        self.gap = self.retransmit_count = 0

        # The timeout in ns, never below the minimum.
        self.min_rto_ns = self.rto_ns = min_rto_ns

    @property
    def target_delay(self) -> int:
        """The delay in ns that the fabric delay is compared with.

        It is the base target, plus `hop_ns` for each link, plus an adder for a
        small fabric window. The adder is looked up in a table: windows that are
        close together share one entry (a "bin"), and so one value.
        """
        w = self.fcwnd_q16

        # The first and last entries are the two limits. In between there are
        # four bins per power of two: the leading bit of w and the next two.
        if w <= self.min_cwnd_q16:
            index = 0
        elif w >= self.max_cwnd_q16:
            index = -1
        else:
            # `exponent` is the position of the leading bit of w, and `quarter`
            # the value of the two bits below it (fewer for the tiniest w).
            exponent = w.bit_length() - 1
            quarter = (w - (1 << exponent)) >> max(0, exponent - 2)
            index = 1 + 4 * exponent + quarter
        return self.base_target_ns + self.hops * self.hop_ns + self.scale_table[index]

    @property
    def cwnd_q16(self) -> int:
        """The smaller window limits packets in flight."""
        return min(self.fcwnd_q16, self.ncwnd_q16)

    @property
    def cwnd(self) -> float:
        """Effective congestion window in packets."""
        return self.cwnd_q16 / Q16

    @property
    def allowed_packets(self) -> int:
        """A fractional window still allows a single, paced packet."""
        return max(1, self.cwnd_q16 // Q16)

    def on_ack(
        self,
        now_ns: int,
        delay_ns: int,
        *,
        ack: int | None = None,
        rtt_ns: int | None = None,
        rx_level: int = 0,
        kind: Literal["ack", "nack", "resource_nack"] = "ack",
    ) -> None:
        """Consume fabric delay (RTT minus turnaround) and NIC level 0–31.

        Supply the cumulative byte ACK and raw RTT in ns. By default an ACK
        advances one MTU, a NACK advances zero bytes and turnaround is zero.

        `now_ns` is the time of arrival. A "nack" reports lost data, a
        "resource_nack" that the receiver had no room for it.
        """

        # A finished flow ignores everything.
        if self.total_bytes is not None and self.snd_una >= self.total_bytes:
            return

        # Fill in what the caller left out. A reply older than one already seen
        # is ignored. A repeat of the newest one still counts as a sample.
        if ack is None:
            ack = self.snd_una + (self.mtu if kind == "ack" else 0)
            if self.total_bytes is not None:
                ack = min(ack, self.total_bytes)
        if ack < self.snd_una:
            return
        if rtt_ns is None:
            rtt_ns = delay_ns

        self._smooth(rtt_ns, delay_ns)

        # A reply ends a run of timeouts.
        self.retransmit_count = 0

        # Count the newly acknowledged packets, rounding up.
        packets = (ack - self.snd_una + self.mtu - 1) // self.mtu
        self.snd_una = ack
        if self.total_bytes is not None and ack >= self.total_bytes:
            return

        # Update both windows, then the gap between packets. A NACK also cuts for
        # the loss, unless the delay has just cut in this round trip.
        self._fabric(now_ns, rtt_ns, packets)
        if kind == "nack":
            self._cut_for_loss(now_ns, rtt_ns)
        self._nic(now_ns, rtt_ns, rx_level, kind == "resource_nack")
        self._pace(rtt_ns)

    def _smooth(self, rtt_ns: int, delay_ns: int) -> None:
        """Take one sample into both moving averages.

        new = (1 - a) * old + a * sample, rounded down, with a = ema_alpha. The
        first sample is taken as it is.
        """
        weight = self.ema_q16 if self.has_sample else Q16
        keep = Q16 - weight
        self.smoothed_rtt_ns = (keep * self.smoothed_rtt_ns + weight * rtt_ns) // Q16
        self.smoothed_delay_ns = (keep * self.smoothed_delay_ns + weight * delay_ns) // Q16
        self.has_sample = True

    def _fabric(self, now_ns: int, rtt_ns: int, packets: int) -> None:
        """Move the fabric window toward the target delay. `packets` were acknowledged."""
        previous = window = self.fcwnd_q16
        target = self.target_delay
        delay_ns = self.smoothed_delay_ns

        # At or below the target: w = w + ai * packets / max(1, w). One window
        # of ACKs thus adds `ai` packets. Below one packet the full `ai` counts.
        if delay_ns <= target:
            window += self.ai_q16 * packets * Q16 // max(Q16, previous)

        # Above it, once per RTT: w = w * (1 - min(max_cut, beta * excess / delay)),
        # where excess = delay - target.
        elif now_ns - self.fabric_marker_ns >= rtt_ns:
            cut = self.beta_q16 * (delay_ns - target) // delay_ns
            window = previous * (Q16 - min(self.max_cut_q16, cut)) // Q16
        window = min(self.max_cwnd_q16, max(self.min_cwnd_q16, window))
        self.fcwnd_q16 = window

        # The marker is the time of the latest cut, also of staying at the floor.
        # Without one it is kept no more than one RTT old, which leaves a cut due.
        if window < previous or window == self.min_cwnd_q16:
            self.fabric_marker_ns = now_ns
        else:
            self.fabric_marker_ns = max(self.fabric_marker_ns, now_ns - rtt_ns)

    def _cut_for_loss(self, now_ns: int, rtt_ns: int) -> None:
        """Cut the fabric window by `max_cut` after a loss, once per RTT."""

        # The marker is shared with the delay-based cut.
        if now_ns - self.fabric_marker_ns >= rtt_ns:
            reduced = self.fcwnd_q16 * (Q16 - self.max_cut_q16) // Q16
            self.fcwnd_q16 = max(self.min_cwnd_q16, reduced)
            self.fabric_marker_ns = now_ns

    def _nic(self, now_ns: int, rtt_ns: int, level: int, resource_nack: bool) -> None:
        """Move the NIC window toward the target buffer level.

        Turning from a cut back to growth needs no wait, and neither does a
        resource NACK that follows growth. Every other step waits until one RTT
        has passed since the marker, which `elapsed` says.
        """
        previous = window = self.ncwnd_q16
        elapsed = now_ns - self.nic_marker_ns >= rtt_ns

        # No room at the receiver: w = w * (1 - max_cut).
        if resource_nack:
            if self.ncwnd_direction == DECREASE and not elapsed:
                return
            window = previous * (Q16 - self.max_cut_q16) // Q16
            self.ncwnd_direction = DECREASE

        # Below the target level: w = w + ai.
        elif level < self.rx_target:
            if self.ncwnd_direction == DECREASE or elapsed:
                window += self.ai_q16
                self.ncwnd_direction = INCREASE

        # At or above it: w = w * (1 - min(max_cut, (level - target) / level)).
        elif elapsed:
            cut = Q16 * (level - self.rx_target) // level
            window = previous * (Q16 - min(self.max_cut_q16, cut)) // Q16
            self.ncwnd_direction = DECREASE
        window = min(self.max_cwnd_q16, max(self.min_ncwnd_q16, window))
        self.ncwnd_q16 = window

        # As for the fabric marker: note the time of a change or of sitting at a
        # limit, else keep the marker at most one RTT old.
        at_limit = window in (self.min_ncwnd_q16, self.max_cwnd_q16)
        if resource_nack or window != previous or at_limit:
            self.nic_marker_ns = now_ns
        else:
            self.nic_marker_ns = max(self.nic_marker_ns, now_ns - rtt_ns)

    def _pace(self, rtt_ns: int) -> None:
        """Set the gap in ns that a window below one packet calls for."""

        # gap = rtt / w, rounded up. A window of 0.5 sends every two RTTs.
        window = self.cwnd_q16
        self.gap = (rtt_ns * Q16 + window - 1) // window if window < Q16 else 0

    def on_timeout(self, now_ns: int) -> None:
        """Use the smoothed RTT on expiry, cutting on the first and fifth.

        The first timeout in a row cuts like a loss. From the fifth on, the
        fabric window drops to its floor. The NIC window does not change.
        """
        self.retransmit_count += 1
        if self.retransmit_count == 1:
            self._cut_for_loss(now_ns, self.smoothed_rtt_ns)
        elif self.retransmit_count >= 5:
            self.fcwnd_q16 = self.min_cwnd_q16
            self.fabric_marker_ns = now_ns

        # The next timeout: twice the smoothed RTT, at least the minimum.
        self.rto_ns = max(self.min_rto_ns, 2 * self.smoothed_rtt_ns)
        self._pace(self.smoothed_rtt_ns)
