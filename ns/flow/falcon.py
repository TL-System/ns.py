"""Falcon: which packets are taken for lost, and how the two windows of Swift react.

Falcon is a reliable transport in the network card, published as the Falcon Networking Transport Protocol
Specification 1.2.0 (Open Compute Project). Pages and sections below are those of this document. This
module has the rules of the sender and knows nothing of the simulator. `ns.packet.falcon` puts them to work.

**Numbers.** The sender cuts a flow into packets and numbers them 0, 1, 2 and so on. This number is the PSN
(packet sequence number). The "base" is the first packet that is not acknowledged.

**Repair of single packets.** The receiver keeps what arrives out of order. Its extended ACK (EACK) says
which of the next 128 packets have arrived. The sender repeats only packets that it takes for lost. Two
events lead to that:

* An "early retransmission", from what the EACKs say. One of two methods decides, see below.
* A timeout. Each packet has its own timer, which starts when the packet leaves.

**By distance.** A packet is lost if one that is more than `ooo_threshold` numbers ahead of it has arrived.

**By time (RACK-TLP).** RACK stands for recent acknowledgment: a packet is lost if another one that left no
earlier has arrived, and if a round trip and a bit more have passed since it left. If its time has not come
yet, it gets a timer. This tolerates packets that overtake each other. If the last packets of a flow are
lost, no EACK tells of it. So after a time without any packet or reply, the sender sends the oldest packet
again and asks for an EACK. This is the tail loss probe (TLP).

**The windows.** `Falcon` is the `Swift` controller with two windows, one for the network (`fcwnd`) and one
for the receiving card (`ncwnd`). Swift over Go-back-N (`ns.packet.swift`) uses only the smaller of the two.
Here each one limits something else, see `FalconWindow.choice`. A packet that is found lost cuts `fcwnd`,
once for a burst.

Where the document leaves something open or contradicts itself, comments say what this module does. Falcon
gives no default values. The defaults are mostly those of Isekai, the simulator of its authors.
"""

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any, Literal

from ns.flow.plb import PLB
from ns.flow.swift import Q16, Swift, _q16

# Packets that the bitmap of an EACK covers (§7.7).
BITMAP_BITS = 128

# The largest windows, in packets: 512 at the receiver (§9), and at the sender what Isekai has.
MAX_RX_WINDOW = 512
MAX_TX_WINDOW = 1024

_MAX_U32 = (1 << 32) - 1


class Falcon(Swift):
    """The settings of a Falcon sender, and its congestion control (§10.3). One for each flow.

    Parameters
    ----------
    initial_fcwnd: float or str
        first window for the network, in packets. Defaults to 32.
    initial_ncwnd: float or str
        first window for the receiving card, in packets, at least 1. Defaults to 64.
    recovery: str
        how lost packets are found: "rack_tlp" (the default) by time, "distance" by their numbers.
    ooo_threshold: int
        with "distance", how many numbers a packet may be behind before it counts as lost, from 0 to
        127. Defaults to 2.
    rack_rtt_factor: float or str
        with "rack_tlp", the part of a round trip that a packet may be late. Defaults to 0.25.
    tlp_rtt_factor: float or str
        with "rack_tlp", the time without any packet or reply before a probe, in round trips. Defaults
        to 2.
    min_tlp_ns: int
        the shortest such time in ns. Defaults to 50000.
    tx_window: int
        most packets from the base to the last one sent, from 1 to 1024. Defaults to 512.
    ack_request_cwnd: float or str
        each packet asks for an ACK at once while `fcwnd` is at most this. Defaults to 2.
    ack_request_log2: int
        with a larger window each 2^n-th packet does, n from 0 to 15. Defaults to 4.
    max_timeouts, max_early_retransmissions: int
        how often one packet may be repeated for each reason. One more loss ends the flow without
        success. Both default to 2^32 - 1.
    swift:
        any other parameter of `Swift`, except `initial_cwnd`.
    """

    def __init__(
        self,
        *,
        initial_fcwnd: float | str = 32,
        initial_ncwnd: float | str = 64,
        recovery: Literal["rack_tlp", "distance"] = "rack_tlp",
        ooo_threshold: int = 2,
        rack_rtt_factor: float | str = 0.25,
        tlp_rtt_factor: float | str = 2,
        min_tlp_ns: int = 50_000,
        tx_window: int = 512,
        ack_request_cwnd: float | str = 2,
        ack_request_log2: int = 4,
        max_timeouts: int = _MAX_U32,
        max_early_retransmissions: int = _MAX_U32,
        **swift: Any,
    ) -> None:
        super().__init__(initial_cwnd=1, **swift)

        # The two windows start apart. `ncwnd` never falls below one packet (§10.3.5).
        self.fcwnd_q16, self.ncwnd_q16 = _q16(initial_fcwnd), _q16(initial_ncwnd)
        self.min_ncwnd_q16 = Q16

        # The factors and thresholds in Q16, and the times in ns.
        self.recovery = recovery
        self.ooo_threshold = ooo_threshold
        self.rack_factor_q16 = _q16(rack_rtt_factor)
        self.tlp_factor_q16 = _q16(tlp_rtt_factor)
        self.min_tlp_ns = min_tlp_ns
        self.tx_window = tx_window
        self.ack_request_q16 = _q16(ack_request_cwnd)
        self.ack_request_log2 = ack_request_log2
        self.max_timeouts = max_timeouts
        self.max_early_retransmissions = max_early_retransmissions

        # Check the values after rounding.
        if recovery not in ("rack_tlp", "distance"):
            raise ValueError(f'Falcon recovery must be "rack_tlp" or "distance", got {recovery!r}.')
        most = self.max_cwnd_q16
        for name, value, low, high in (
            ("initial_fcwnd (Q16)", self.fcwnd_q16, self.min_cwnd_q16, most),
            ("initial_ncwnd (Q16)", self.ncwnd_q16, Q16, most),
            ("ooo_threshold", ooo_threshold, 0, BITMAP_BITS - 1),
            ("rack_rtt_factor (Q16)", self.rack_factor_q16, 1, _MAX_U32),
            ("tlp_rtt_factor (Q16)", self.tlp_factor_q16, 1, _MAX_U32),
            ("min_tlp_ns", min_tlp_ns, 1, (1 << 64) - 1),
            ("tx_window", tx_window, 1, MAX_TX_WINDOW),
            ("ack_request_cwnd (Q16)", self.ack_request_q16, 0, most),
            ("ack_request_log2", ack_request_log2, 0, 15),
            ("max_timeouts", max_timeouts, 1, _MAX_U32),
            ("max_early_retransmissions", max_early_retransmissions, 1, _MAX_U32),
        ):
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"Falcon {name} must be an integer from {low} to {high}.")

    def on_reply(
        self, now_ns: int, *, rtt_ns: int, delay_ns: int, packets: int, rx_level: int, nack: bool
    ) -> None:
        """Take the event of an ACK, or of a NACK for a full receive buffer (p. 92).

        `delay_ns` is the round trip without the wait at the receiver. `packets` are acknowledged for
        the first time. Both windows move as in Swift, and then the gap between two packets.
        """
        self._smooth(rtt_ns, delay_ns)
        self._fabric(now_ns, rtt_ns, packets)
        self._nic(now_ns, rtt_ns, rx_level, nack)
        self._pace(rtt_ns)

    def on_repeat(self, now_ns: int, count: int) -> None:
        """Take the event of one packet that is found lost, for the `count`-th time (p. 92).

        The first loss of a packet cuts the window, but only once in a round trip, so a burst of
        losses counts once. The fifth sets it to its minimum. Falcon's text also describes `count` as
        a number of the connection. Then a burst of five lost packets would set the window to its
        minimum. We count for each packet, as Table 24 says.
        """

        # The event brings no round trip of its own, so the guard uses the smoothed one, and before the
        # first measurement the timeout. A reply moves the marker to one of its own round trips ago.
        # So if the EACK that finds the loss took less time than the smoothed round trip, no whole
        # one has passed since the marker, and this loss does not cut the window.
        if count == 1:
            self._cut_for_loss(now_ns, self.smoothed_rtt_ns if self.has_sample else self.rto_ns)
        elif count >= 5:
            self.fcwnd_q16, self.fabric_marker_ns = self.min_cwnd_q16, now_ns

        # The gap belongs to the new window. The timeout changes only here.
        self._pace(self.smoothed_rtt_ns)
        self.rto_ns = max(2 * self.smoothed_rtt_ns, self.min_rto_ns)

    def rack_rto_ns(self, rtt_ns: int, smoothed_rtt_ns: int) -> int:
        """How long after its departure RACK takes a packet for lost (p. 75), rounded up."""
        return rtt_ns + -(-smoothed_rtt_ns * self.rack_factor_q16 // Q16)

    def tlp_pto_ns(self, smoothed_rtt_ns: int) -> int:
        """How long nothing must happen before a probe (p. 75), rounded up."""
        return max(-(-smoothed_rtt_ns * self.tlp_factor_q16 // Q16), self.min_tlp_ns)


class Place(Enum):
    """Where a packet of the window is."""

    # It has left and is not acknowledged. Its timer runs.
    IN_FLIGHT = 0

    # It was found lost and waits to leave again, in the second case as a probe. It has no timer.
    WAITING = 1
    WAITING_AS_PROBE = 2

    ACKED = 3


@dataclass(slots=True)
class SentPacket:
    """What the sender knows about one packet that has left (§9.1.1)."""

    sent_ns: int  # When it left last.
    place: Place = Place.IN_FLIGHT
    rack_due_ns: int | None = None  # When RACK takes it for lost, if RACK has set its timer.
    timeouts: int = 0  # How often it was found lost by its timeout,
    early: int = 0  # and by an early retransmission or as a probe.


class FalconWindow:
    """The packets of one flow that are on their way, from the first unacknowledged one on.

    Call `on_frame` when a packet leaves, `on_reply` for each reply and `on_timer` at the time `due_ns`.
    After each of them `choice` says what the sender may send, and `due_ns` when to look again.

    Parameters
    ----------
    cc: Falcon
        the settings and the congestion control.
    count: int
        the packets of the flow.
    plb: PLB or None
        sees the ACKs, and says when the flow moves to another path. Defaults to None.
    """

    def __init__(self, cc: Falcon, count: int, plb: PLB | None = None) -> None:
        self.cc, self.count, self.plb = cc, count, plb

        # The base, and one entry for each packet from the base to the last one that has left.
        self.base = 0
        self.packets: list[SentPacket] = []

        # RACK: the latest departure that a reply has told of, and the time that a packet may take.
        self.rack_xmit_ns = self.rack_rto_ns = 0

        # The probe: the time that must pass, when a packet last left or a reply arrived, and whether
        # the probe of the present silence is decided.
        self.tlp_pto_ns = self.last_activity_ns = 0
        self.probed = False

        # Packets that have left, repeated ones included.
        self.departures = 0

        # A packet was lost more often than its maximum allows.
        self.failed = False

        # For the user: how many packets were found lost, by each kind of event.
        self.timeouts = self.early_retransmissions = 0

    @property
    def next(self) -> int:
        """The number of the next new packet."""
        return self.base + len(self.packets)

    def outstanding(self) -> int:
        """Packets that have left and are not acknowledged (DORC, p. 68)."""
        return sum(p.place is not Place.ACKED for p in self.packets)

    def repeats_in_flight(self) -> int:
        """Repeated packets that are on their way (DORRC, pp. 70-71)."""
        return sum(p.place is Place.IN_FLIGHT and p.timeouts + p.early > 0 for p in self.packets)

    def choice(self) -> tuple[int, bool] | None:
        """The packet that may leave now, and whether it is a probe. None if there is none.

        Both windows count in whole packets, and one packet is always allowed (p. 94). `fcwnd` limits
        the numbers: a packet must be less than `fcwnd` ahead of the base. `ncwnd` limits how many are on
        their way, and for repeated packets it counts only repeated ones (§9.1.2).

        Packets that wait to leave again go before new ones, lowest number first. If the windows stop
        them, they would stop a new packet too.
        """
        fcwnd = max(1, self.cc.fcwnd_q16 // Q16)
        ncwnd = max(1, self.cc.ncwnd_q16 // Q16)
        for psn, packet in enumerate(self.packets, self.base):
            if packet.place in (Place.WAITING, Place.WAITING_AS_PROBE):
                if psn < self.base + fcwnd and self.repeats_in_flight() < ncwnd:
                    return psn, packet.place is Place.WAITING_AS_PROBE
                return None

        psn = self.next
        if (
            psn < self.count
            and psn < self.base + min(fcwnd, self.cc.tx_window)
            and self.outstanding() < ncwnd
        ):
            return psn, False
        return None

    def asks_for_ack(self, psn: int, probe: bool) -> bool:
        """The bit AR of the next packet to leave: the receiver should answer at once (p. 71)."""
        return (
            probe
            or psn + 1 == self.count
            or self.cc.fcwnd_q16 <= self.cc.ack_request_q16
            or (self.departures + 1) % (1 << self.cc.ack_request_log2) == 0
        )

    def on_frame(self, now_ns: int) -> tuple[int, bool, bool]:
        """Let the chosen packet leave. Return its number and its two bits, AR and ER.

        ER asks for an extended ACK. Only a probe has it.
        """
        choice = self.choice()
        if choice is None:
            raise ValueError("The windows let no packet leave.")
        psn, probe = choice
        ack_request = self.asks_for_ack(psn, probe)
        if psn == self.next:
            self.packets.append(SentPacket(now_ns))
        else:
            packet = self.packets[psn - self.base]
            packet.place, packet.sent_ns = Place.IN_FLIGHT, now_ns
        self.departures += 1
        self.last_activity_ns, self.probed = now_ns, False
        return psn, ack_request, probe

    def _lose(
        self,
        kind: Literal["timeout", "early", "probe"],
        test: Callable[[int, SentPacket], bool],
        now_ns: int,
    ) -> None:
        """Take all packets in flight that pass the test for lost, in the order of their numbers.

        Each is one event of the congestion control, before it leaves again, so the smaller window
        already holds for it. If one of them has used up its repetitions, the flow fails.
        """
        lost = [
            p
            for psn, p in enumerate(self.packets, self.base)
            if p.place is Place.IN_FLIGHT and test(psn, p)
        ]
        timeout = kind == "timeout"
        limit = self.cc.max_timeouts if timeout else self.cc.max_early_retransmissions
        if self.failed or any((p.timeouts if timeout else p.early) >= limit for p in lost):
            self.failed = True
            return

        for p in lost:
            if timeout:
                p.timeouts += 1
                self.timeouts += 1
            else:
                p.early += 1
                self.early_retransmissions += 1
            p.place = Place.WAITING_AS_PROBE if kind == "probe" else Place.WAITING
            p.rack_due_ns = None
            self.cc.on_repeat(now_ns, p.timeouts + p.early)

    def rack_sees(self, psn: int, p: SentPacket) -> bool:
        """RACK looks at packets that the bitmap covers and that left no later than the latest one
        that a reply has told of (p. 75)."""
        return psn < self.base + BITMAP_BITS and p.sent_ns <= self.rack_xmit_ns

    def _search(self, bitmap: int, own: bool, rtt_ns: int, now_ns: int) -> None:
        """Look for lost packets after an EACK (§9.1.4)."""
        if self.cc.recovery == "distance":
            # The highest packet that has arrived. The bit OWN says that the receiver dropped one beyond
            # its window. Then every packet is suspect.
            highest = self.base + bitmap.bit_length() - 1

            # In both cases a round trip must have passed since the packet left (p. 73).
            def lost(psn: int, p: SentPacket) -> bool:
                far = bitmap != 0 and psn + self.cc.ooo_threshold < highest
                return (own or far) and p.sent_ns + rtt_ns <= now_ns

            self._lose("early", lost, now_ns)
            return

        def late(psn: int, p: SentPacket) -> bool:
            return self.rack_sees(psn, p) and p.sent_ns + self.rack_rto_ns <= now_ns

        self._lose("early", late, now_ns)

        # The others get a timer for the time that is left. With RACK the bit OWN has no meaning.
        for psn, p in enumerate(self.packets, self.base):
            if p.place is Place.IN_FLIGHT and self.rack_sees(psn, p):
                p.rack_due_ns = p.sent_ns + self.rack_rto_ns

    def on_reply(
        self,
        now_ns: int,
        *,
        base: int,
        sent_ns: int,
        turnaround_ns: int,
        rx_level: int,
        bitmap: int | None = None,
        own: bool = False,
        nack: bool = False,
    ) -> None:
        """Take one ACK or NACK (§9.2.3, §9.2.4).

        Parameters
        ----------
        now_ns: int
            when it arrives.
        base: int
            every packet below this number has arrived.
        sent_ns: int
            when the packet left that arrived last before the reply was made.
        turnaround_ns: int
            from the arrival of that packet to the departure of the reply.
        rx_level: int
            how full the receive buffer is, from 0 to 31.
        bitmap: int or None
            of an EACK: bit n says that packet base + n has arrived. None for other replies.
        own: bool
            of an EACK: a packet was dropped beyond the window of the receiver.
        nack: bool
            a packet found no room in the receive buffer.
        """
        if base > self.next or (bitmap or 0) >> max(0, self.next - base):
            raise ValueError("Falcon feedback acknowledges packets that never left.")
        if self.failed or self.base >= self.count:
            return
        self.last_activity_ns, self.probed = now_ns, False

        # A reply that was overtaken by a later one is dropped whole.
        if base < self.base:
            return

        # Forget the packets below the base, and note those of the bitmap.
        before = self.outstanding()
        del self.packets[: base - self.base]
        self.base = base
        for n, p in enumerate(self.packets[:BITMAP_BITS]):
            if (bitmap or 0) >> n & 1:
                p.place, p.rack_due_ns = Place.ACKED, None
        acked = before - self.outstanding()

        # After the last packet there is nothing left to control.
        if base >= self.count:
            return

        # The congestion control comes before the search for lost packets. PLB compares with the target
        # and the windows from before this reply. A NACK does not count for it.
        cc, rtt_ns = self.cc, now_ns - sent_ns
        target_ns, window_q16 = cc.target_delay, cc.cwnd_q16
        cc.on_reply(
            now_ns,
            rtt_ns=rtt_ns,
            delay_ns=rtt_ns - turnaround_ns,
            packets=acked,
            rx_level=rx_level,
            nack=nack,
        )
        if self.plb is not None and not nack:
            self.plb.on_ack(acked, cc.smoothed_delay_ns, target_ns, window_q16)

        # The times of RACK and of the probe. A NACK updates them too, but it starts no search: its
        # packet is repeated when an EACK, a probe or its timeout finds it lost.
        self.rack_xmit_ns = max(self.rack_xmit_ns, sent_ns)
        self.rack_rto_ns = cc.rack_rto_ns(rtt_ns, cc.smoothed_rtt_ns)
        self.tlp_pto_ns = cc.tlp_pto_ns(cc.smoothed_rtt_ns)
        if bitmap is not None:
            self._search(bitmap, own, rtt_ns, now_ns)

    def _probe_due_ns(self) -> int | None:
        """When the probe is due. There is none before the first measurement (§9.1.4.3)."""
        rack = self.cc.recovery == "rack_tlp"
        if rack and self.cc.has_sample and not self.probed and self.packets:
            return self.last_activity_ns + self.tlp_pto_ns
        return None

    def due_ns(self) -> int | None:
        """When `on_timer` must run next: the earliest of all timers. It can lie in the past."""
        if self.failed:
            return None
        probe = self._probe_due_ns()
        times = [] if probe is None else [probe]
        for p in self.packets:
            if p.place is Place.IN_FLIGHT:
                times.append(p.sent_ns + self.cc.rto_ns)
                if p.rack_due_ns is not None:
                    times.append(p.rack_due_ns)
        return min(times, default=None)

    def on_timer(self, now_ns: int) -> None:
        """Run what is due: RACK first, then the timeouts, then the probe."""

        # A loss can change the timeout. The one from before still counts for this moment.
        rto_ns, probe_ns = self.cc.rto_ns, self._probe_due_ns()

        def rack(_: int, p: SentPacket) -> bool:
            return p.rack_due_ns is not None and p.rack_due_ns <= now_ns

        self._lose("early", rack, now_ns)
        self._lose("timeout", lambda _, p: p.sent_ns + rto_ns <= now_ns, now_ns)

        # The probe is the oldest packet. If that one already waits to leave again, there is none.
        if probe_ns is not None and probe_ns <= now_ns:
            self._lose("probe", lambda psn, _: psn == self.base, now_ns)
            self.probed = True
