"""Swift over RoCE, following Days' executor/src/swift.rs.

Kumar et al. (SIGCOMM 2020) and Falcon v1.2 repair individual losses. Days
uses Go-back-N and a single timer per flow. Its second window follows the
fill of a per-flow packet and byte buffer. One gain smooths both buffer
counts, the round-trip time and the part spent in the network.
"""

from collections.abc import Hashable
from typing import Literal, cast

import simpy

from ns.flow.flow import Flow
from ns.flow.swift import Swift
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.roce_generator import RoCEPacketGenerator, switch_count
from ns.packet.roce_sink import SwiftSink
from ns.utils.schedule import to_ns


class SwiftRoCE(RoCEPacketGenerator):
    """Send with cc=Swift(...) and a fresh SwiftSink on the receiving host.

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

    The others are those of `RoCEPacketGenerator`.
    """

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
    ) -> None:
        if not isinstance(cc, Swift) or not isinstance(sink, SwiftSink):
            raise ValueError("SwiftRoCE needs cc=Swift(...) and sink=SwiftSink(...).")
        if cc._bound or sink._weight:
            raise ValueError("Use a fresh Swift controller and SwiftSink for each flow.")
        if host is sink.host or host.env is not env or sink.host.env is not env:
            raise ValueError("Use two different hosts in the same environment.")
        if cc.total_bytes is not None and cc.total_bytes != flow.size:
            raise ValueError(f"Swift total_bytes is {cc.total_bytes}, expected {flow.size}.")
        if flow.path is not None and len(flow.path) < 2:
            raise ValueError("The Swift path must include both hosts.")
        # A buffer smaller than a frame would refuse every copy of it forever.
        if 0 < sink.rx_bytes < min(mtu, sink.size):
            raise ValueError(f"rx_bytes={sink.rx_bytes} cannot hold a frame of {mtu} bytes.")

        for endpoint in (host, sink.host):
            if flow.fid in endpoint.senders or flow.fid in endpoint.receivers:
                raise ValueError(f"Choose an unused flow ID, {flow.fid} is already registered.")

        super().__init__(env, flow, host=host, mtu=mtu, rto=rto, sink=sink, priority=priority)

        # One controller supplies both windows and the receiver's smoothing.
        self.congestion_control = self._swift = cc
        cc._bound = True
        cc.mtu = mtu
        cc.total_bytes = self.size
        cc.min_rto_ns = cc.rto_ns = self.rto_ns
        self.window = cc.allowed_packets * mtu  # Whole payload bytes.

        # A path has one link more than switches. If it is unknown, keep the
        # number that the script gave, or assume a direct link.
        switches = switch_count(host, flow)
        cc.hops = cc.hops or 1 if switches is None else switches + 1

        sink._weight = cc.ema_q16
        sink.rx_bytes = sink.rx_bytes or sink.rx_packets * mtu
        sink.host.next_packet_id()  # Days reserves a token for the drain timer.

    def _turn_ns(self) -> int:
        """The earliest start of the next frame, one gap after the last.

        The gap is zero while the window is larger than one packet.
        """
        return self._last_frame_ns + self._swift.gap

    def _in_flight(self) -> bool:
        """After a rewind, time only the replay that actually gets a turn."""
        return self.snd_una < self.next_psn

    def _timeout(self, _: int) -> None:
        """Only an expiry revises the RTO. Go back with the new window and gap."""
        self._swift.on_timeout(to_ns(self.env.now))
        self.rto_ns = self._swift.rto_ns
        self.window = self._swift.allowed_packets * self.mtu
        super()._timeout(0)

    def put(self, packet: Packet) -> None:
        """Feed Swift the delay sample before Go-back-N decides when to send."""
        if packet.turnaround_ns is None or packet.sent_time is None:
            raise ValueError("Swift needs feedback sent through the receiving host's card.")
        ack = packet.ack
        sent = self.bytes_emitted
        if ack is None or not 0 <= ack <= sent or (ack != self.size and ack % self.mtu):
            raise ValueError(f"Swift ACK {ack} must be a frame boundary from 0 to {sent}.")

        # T4 is now. The card stamped T3 - T2 at the start of the reply.
        now = to_ns(self.env.now)
        rtt = now - to_ns(packet.sent_time)
        if not 0 <= packet.turnaround_ns <= rtt:
            raise ValueError(f"Swift turnaround {packet.turnaround_ns} ns exceeds RTT {rtt} ns.")

        # A reply is a "swift_ack", "swift_nack" or "swift_resource_nack".
        kind = cast(Literal["ack", "nack", "resource_nack"], packet.kind.removeprefix("swift_"))
        self._swift.on_ack(
            now,
            rtt - packet.turnaround_ns,
            ack=ack,
            rtt_ns=rtt,
            rx_level=packet.rx_level,
            kind=kind,
        )
        self.window = self._swift.allowed_packets * self.mtu
        super().put(packet)
