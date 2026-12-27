"""Swift, Kumar et al., SIGCOMM 2020, Algorithm 1 and §3.5.

Days follows Falcon v1.2 §10 for the sender. It smooths fabric delay,
grows at target equality and uses the NIC buffer level for the second
window. It applies the paper's inverse-square-root scaling through a
130-entry table. Windows and gains use Q16.16, and gaps round up to ns.
The transport measures delays, detects loss and enforces the gap.
"""

from fractions import Fraction
from math import isqrt
from typing import Literal

Q16 = 1 << 16
INCREASE, DECREASE = 0, 1


def _q16(value: float | str) -> int:
    """Round a decimal configuration value to nearest, ties to even."""
    return round(Fraction(str(value)) * Q16)


def _scale_table(low: int, high: int, extra_ns: int) -> tuple[int, ...]:
    """Tabulate the inverse-square-root delay adder in whole ns."""
    if not extra_ns or low == high:
        return (0,) * 130
    # Keep 16 extra fractional bits in each square root.
    lo, hi = isqrt(low << 32), isqrt(high << 32)

    def adder(window: int) -> int:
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
    The caller supplies the minimum timeout and reports live expiries only.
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
        self.mtu = mtu
        self.total_bytes = total_bytes
        self.snd_una = 0
        self.min_cwnd_q16 = _q16(min_cwnd)
        self.max_cwnd_q16 = max_cwnd * Q16
        self.ai_q16 = _q16(ai)
        self.beta_q16 = _q16(beta)
        self.max_cut_q16 = _q16(max_cut)
        self.ema_q16 = _q16(ema_alpha)
        self.rx_target = rx_target
        self._path_target = base_target_ns + hops * hop_ns
        self.scale_table = _scale_table(
            self.min_cwnd_q16, self.max_cwnd_q16, flow_scale_ns
        )

        self.fcwnd_q16 = self.ncwnd_q16 = _q16(initial_cwnd)
        self.ncwnd_direction = INCREASE
        self.fabric_marker_ns = self.nic_marker_ns = 0
        self.smoothed_rtt_ns = self.smoothed_delay_ns = 0
        self.has_sample = False
        self.gap = self.retransmit_count = 0
        self.min_rto_ns = self.rto_ns = min_rto_ns

    @property
    def target_delay(self) -> int:
        """Add the delay of the bin containing the current fabric window."""
        w = self.fcwnd_q16
        if w <= self.min_cwnd_q16:
            index = 0
        elif w >= self.max_cwnd_q16:
            index = -1
        else:
            exponent = w.bit_length() - 1
            quarter = (w - (1 << exponent)) >> max(0, exponent - 2)
            index = 1 + 4 * exponent + quarter
        return self._path_target + self.scale_table[index]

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
        """
        if self.total_bytes is not None and self.snd_una >= self.total_bytes:
            return
        if ack is None:
            ack = self.snd_una + (self.mtu if kind == "ack" else 0)
            if self.total_bytes is not None:
                ack = min(ack, self.total_bytes)
        if ack < self.snd_una:
            return
        if rtt_ns is None:
            rtt_ns = delay_ns
        weight = self.ema_q16 if self.has_sample else Q16
        keep = Q16 - weight
        self.smoothed_rtt_ns = (keep * self.smoothed_rtt_ns + weight * rtt_ns) // Q16
        self.smoothed_delay_ns = (
            keep * self.smoothed_delay_ns + weight * delay_ns
        ) // Q16
        self.has_sample = True
        self.retransmit_count = 0
        packets = (ack - self.snd_una + self.mtu - 1) // self.mtu
        self.snd_una = ack
        if self.total_bytes is not None and ack >= self.total_bytes:
            return

        self._fabric(now_ns, rtt_ns, packets)
        if kind == "nack":
            self._cut_for_loss(now_ns, rtt_ns)
        self._nic(now_ns, rtt_ns, rx_level, kind == "resource_nack")
        self._pace(rtt_ns)

    def _fabric(self, now_ns: int, rtt_ns: int, packets: int) -> None:
        previous = window = self.fcwnd_q16
        target = self.target_delay
        delay_ns = self.smoothed_delay_ns
        if delay_ns <= target:
            window += self.ai_q16 * packets * Q16 // max(Q16, previous)
        elif now_ns - self.fabric_marker_ns >= rtt_ns:
            cut = self.beta_q16 * (delay_ns - target) // delay_ns
            window = previous * (Q16 - min(self.max_cut_q16, cut)) // Q16
        window = min(self.max_cwnd_q16, max(self.min_cwnd_q16, window))
        self.fcwnd_q16 = window
        if window < previous or window == self.min_cwnd_q16:
            self.fabric_marker_ns = now_ns
        else:
            self.fabric_marker_ns = max(self.fabric_marker_ns, now_ns - rtt_ns)

    def _cut_for_loss(self, now_ns: int, rtt_ns: int) -> None:
        if now_ns - self.fabric_marker_ns >= rtt_ns:
            reduced = self.fcwnd_q16 * (Q16 - self.max_cut_q16) // Q16
            self.fcwnd_q16 = max(self.min_cwnd_q16, reduced)
            self.fabric_marker_ns = now_ns

    def _nic(self, now_ns: int, rtt_ns: int, level: int, resource_nack: bool) -> None:
        previous = window = self.ncwnd_q16
        elapsed = now_ns - self.nic_marker_ns >= rtt_ns
        if resource_nack:
            if self.ncwnd_direction == DECREASE and not elapsed:
                return
            window = previous * (Q16 - self.max_cut_q16) // Q16
            self.ncwnd_direction = DECREASE
        elif level < self.rx_target:
            if self.ncwnd_direction == DECREASE or elapsed:
                window += self.ai_q16
                self.ncwnd_direction = INCREASE
        elif elapsed:
            cut = Q16 * (level - self.rx_target) // level
            window = previous * (Q16 - min(self.max_cut_q16, cut)) // Q16
            self.ncwnd_direction = DECREASE
        window = min(self.max_cwnd_q16, max(self.min_cwnd_q16, window))
        self.ncwnd_q16 = window
        at_limit = window in (self.min_cwnd_q16, self.max_cwnd_q16)
        if resource_nack or window != previous or at_limit:
            self.nic_marker_ns = now_ns
        else:
            self.nic_marker_ns = max(self.nic_marker_ns, now_ns - rtt_ns)

    def _pace(self, rtt_ns: int) -> None:
        window = self.cwnd_q16
        self.gap = (rtt_ns * Q16 + window - 1) // window if window < Q16 else 0

    def on_timeout(self, now_ns: int) -> None:
        """Use the smoothed RTT on expiry, cutting on the first and fifth."""
        self.retransmit_count += 1
        if self.retransmit_count == 1:
            self._cut_for_loss(now_ns, self.smoothed_rtt_ns)
        elif self.retransmit_count >= 5:
            self.fcwnd_q16 = self.min_cwnd_q16
            self.fabric_marker_ns = now_ns
        self.rto_ns = max(self.min_rto_ns, 2 * self.smoothed_rtt_ns)
        self._pace(self.smoothed_rtt_ns)
