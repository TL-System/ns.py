"""The sending side of Swift over RoCE, following Days' executor/src/swift.rs.

RoCE carries a stream of bytes in frames of at most one MTU (maximum
transmission unit) of payload. Swift decides how many frames may be on the way
at once. The controller in `ns.flow.swift` does that arithmetic. This module
takes the measurements it needs and obeys what it decides.

**A delay sample.** Every reply echoes when the frame that caused it was sent,
so its arrival gives a round-trip time (RTT). The reply also says how long it
waited at the receiver for its turn at the network card (the turnaround).
RTT minus turnaround is the "fabric delay". Only that wait is left out: the time
to send either frame onto a link stays in. A delay below the target grows the
window, and a delay above it shrinks the window.

**Two windows.** The fabric window follows the fabric delay. The NIC window
follows how full the buffer of the receiving network card (NIC) is, which each
reply reports. The smaller of the two limits the sender. The limit is in
packets and may be a fraction. One gain (`ema_alpha`) smooths the round-trip
time, the fabric delay and both measures of the receiver's buffer.

**Below one packet.** A sender cannot send part of a frame. It keeps one frame
on the way and leaves a gap of RTT / window between the starts of two frames,
so a window of 0.5 sends one frame every two round trips. With a window of one
packet or more the gap is zero.

**Losses.** Swift itself is described with repair of single frames (Kumar et
al., SIGCOMM 2020, and the Falcon v1.2 hardware transport). Days uses
Go-back-N instead: after a loss the sender goes back to the first missing byte
and sends everything from there again. One timer per flow detects the losses
that no NACK (negative acknowledgment) reports.

**Another path.** With `plb=` the sender counts how many round trips in a row
saw long delays, and moves the flow after enough of them (see `ns.flow.plb`).
Each frame carries the flow's present label, which the switches hash.
"""

from collections.abc import Hashable
from typing import Literal, cast

import simpy

from ns.flow.flow import Flow
from ns.flow.plb import PLB
from ns.flow.swift import Swift
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.roce_generator import RoCEPacketGenerator, switch_count
from ns.packet.roce_sink import SwiftSink
from ns.utils.schedule import to_ns

type _ReplyKind = Literal["ack", "nack", "resource_nack"]


class SwiftRoCE(RoCEPacketGenerator):
    """Send one RoCE flow under Swift congestion control.

    It needs cc=Swift(...) and a fresh SwiftSink on the receiving host.

    The delay target grows with the number of links on the way to the receiver.
    The sender takes it from `Network.route`, else from `Flow.path` (which
    includes both hosts), else from `Swift(hops=...)`.

    Parameters
    ----------
    mtu: int
        largest payload of a frame in bytes.
    rto: float
        first and smallest retransmission timeout in seconds, or 0 for none.
    cc: Swift
        the controller, a new one for each flow. The sender fills in the flow
        size, the MTU, the smallest timeout and the number of links.
    sink: SwiftSink
        the receiver on the other host, a new one for each flow.
    plb: PLB or None
        moves the flow to another path when its path stays congested, a new one for each flow. The
        flow needs a route from `Network.route_by_label`. Defaults to None, which keeps the first
        path.

    The others are those of `RoCEPacketGenerator`.
    """

    # Data frames carry this kind, which tells a SwiftSink and the host's card
    # that they belong to Swift.
    _data_kind = "swift_data"

    def __init__(
        self,
        env: simpy.Environment,
        flow: Flow,
        *,
        host: Host,
        mtu: int,
        rto: float,
        cc: Swift,
        sink: SwiftSink,
        priority: Hashable | None = None,
        plb: PLB | None = None,
    ) -> None:
        # Both halves keep state for one flow, so neither may be shared or reused.
        # A bound controller has `_bound` set, and a bound sink has a gain.
        if not isinstance(cc, Swift) or not isinstance(sink, SwiftSink):
            raise ValueError("SwiftRoCE needs cc=Swift(...) and sink=SwiftSink(...).")
        if type(cc) is not Swift and self._data_kind == "swift_data":
            # Plain Swift need not load Falcon just to rule it out.
            from ns.flow.falcon import Falcon

            if isinstance(cc, Falcon):
                raise ValueError("Use FalconRoCE for cc=Falcon(...).")
        if cc._bound or sink._weight:
            raise ValueError("Use a fresh Swift controller and SwiftSink for each flow.")

        # The two ends and the flow size must be consistent.
        if host is sink.host or host.env is not env or sink.host.env is not env:
            raise ValueError("Use two different hosts in the same environment.")
        if cc.total_bytes is not None and cc.total_bytes != flow.size:
            raise ValueError(f"Swift total_bytes is {cc.total_bytes}, expected {flow.size}.")
        if flow.path is not None and len(flow.path) < 2:
            raise ValueError("The Swift path must include both hosts.")

        # A buffer smaller than a frame would refuse every copy of it forever.
        if 0 < sink.rx_bytes < min(mtu, sink.size):
            raise ValueError(f"rx_bytes={sink.rx_bytes} cannot hold a frame of {mtu} bytes.")

        # PLB draws new labels, so the switches must route this flow by label.
        labels = host.flow_labels.get(flow.fid)
        if plb is not None and (labels is None or plb._bound):
            raise ValueError("plb= needs a fresh PLB, and net.route_by_label for this flow first.")

        # A host finds its endpoints by flow ID, so the ID must be new on both.
        for endpoint in (host, sink.host):
            if flow.fid in endpoint.senders or flow.fid in endpoint.receivers:
                raise ValueError(f"Choose an unused flow ID, {flow.fid} is already registered.")

        super().__init__(env, flow, host=host, mtu=mtu, rto=rto, sink=sink, priority=priority)

        # The first label. PLB chooses the later ones.
        self.plb, self._labels = plb, labels
        if labels is not None:
            self.flow_label = labels.after(0)
        if plb is not None:
            plb._bound = True

        # One controller supplies both windows and the receiver's smoothing.
        self.congestion_control = self._swift = cc
        cc._bound = True

        # Tell the controller the facts of this flow: sizes in bytes, times in ns.
        cc.mtu = mtu
        cc.total_bytes = self.size
        cc.min_rto_ns = cc.rto_ns = self.rto_ns

        # Go-back-N counts its window in bytes, so allow whole frames of payload.
        self.window = cc.allowed_packets * mtu

        # A path has one link more than switches. If it is unknown, keep the
        # number that the script gave, or assume a direct link.
        switches = switch_count(host, flow)

        # The target delay counts these links.
        cc.hops = cc.hops or 1 if switches is None else switches + 1

        # The receiver smooths its buffer fill with the sender's gain (Q16, see
        # `ns.flow.swift`). Unless set, its byte limit is `rx_packets` full frames.
        sink._weight = cc.ema_q16
        sink.rx_bytes = sink.rx_bytes or sink.rx_packets * mtu

        # Days gives its receive-buffer timer an ID from the host's packet IDs.
        # Take one here too, so that later packets get the same IDs as in Days.
        sink.host.next_packet_id()

    def _turn_ns(self) -> int:
        """The earliest start of the next frame, one gap after the last, in ns.

        The gap is zero while the window is one packet or more. Then the window
        and the host's card alone decide when the next frame goes.
        """
        return self._last_frame_ns + self._swift.gap

    def _in_flight(self) -> bool:
        """Say whether any frame is on the way, which is when the timer runs.

        `next_psn` is the offset of the next byte to send and `snd_una` that of
        the first unacknowledged one. A rewind (after a NACK or a timeout) makes
        them equal, so nothing counts as on the way until a repeated frame is
        really sent. A frame that still waits for its gap or for the card cannot
        be lost, and timing it could cut the window again for no reason.
        """
        return self.snd_una < self.next_psn

    def _timeout(self, _: int) -> None:
        """Go back to the first missing byte, with the new window and gap.

        Only an expiry changes the retransmission timeout (RTO). The replies in
        between change the smoothed RTT that the next expiry will use.
        """

        # Let the controller cut, then take over its timeout and window.
        self._swift.on_timeout(to_ns(self.env.now))
        self.rto_ns = self._swift.rto_ns
        self.window = self._swift.allowed_packets * self.mtu

        # Go-back-N rewinds and asks for a turn.
        super()._timeout(0)

    def put(self, packet: Packet) -> None:
        """Feed Swift the delay sample before Go-back-N decides when to send.

        Four times matter. The sender starts a data frame at T1, it arrives at
        T2, the receiver's card starts the reply at T3, and the reply arrives at
        T4. The fabric delay is (T4 - T1) - (T3 - T2). Each difference uses
        only one host's clock.
        """

        # A reply must carry both timestamps and acknowledge whole frames.
        if packet.turnaround_ns is None or packet.sent_time is None:
            raise ValueError("Swift needs feedback sent through the receiving host's card.")
        ack = packet.ack
        sent = self.bytes_emitted
        if ack is None or not 0 <= ack <= sent or (ack != self.size and ack % self.mtu):
            raise ValueError(f"Swift ACK {ack} must be a frame boundary from 0 to {sent}.")

        # T4 is now and `sent_time` is T1. The card stamped T3 - T2 (in ns) when
        # it started to send the reply.
        now = to_ns(self.env.now)
        rtt = now - to_ns(packet.sent_time)
        if not 0 <= packet.turnaround_ns <= rtt:
            raise ValueError(f"Swift turnaround {packet.turnaround_ns} ns exceeds RTT {rtt} ns.")

        # A reply is a "swift_ack", "swift_nack" or "swift_resource_nack". The
        # controller gets the fabric delay, the raw RTT and the NIC level.
        kind = cast(_ReplyKind, packet.kind.removeprefix("swift_"))

        # PLB needs the old target and window only for replies that count toward its round.
        sample = None
        if self.plb is not None and kind != "resource_nack" and self.snd_una <= ack < self.size:
            sample = ack - self.snd_una, self._swift.target_delay, self._swift.cwnd_q16

        self._swift.on_ack(
            now,
            rtt - packet.turnaround_ns,
            ack=ack,
            rtt_ns=rtt,
            rx_level=packet.rx_level,
            kind=kind,
        )

        if sample is not None:
            self._balance(*sample)

        # Apply the new window first, so Go-back-N decides with it.
        self.window = self._swift.allowed_packets * self.mtu
        super().put(packet)

    def _balance(self, acked: int, target_ns: int, window_q16: int) -> None:
        """Let PLB count this reply, and take a new label if the flow moves (Falcon 1.2.0 §10.4).

        `acked` is in bytes. The target and the window are those before Swift changed them, as
        `ComputePlb` asks for the "old window" and compares with the target that Swift used. The
        delay includes this reply's sample.
        """
        assert self.plb is not None and self._labels is not None
        packets = (acked + self.mtu - 1) // self.mtu
        if self.plb.on_ack(packets, self._swift.smoothed_delay_ns, target_ns, window_q16):
            # Frames that the card sends from now on take the new path. Replies to the old frames
            # still count, and Go-back-N may take the overtaken ones for lost.
            self.flow_label = self._labels.after(self.plb.moves)
