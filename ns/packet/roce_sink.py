"""Cumulative ACKs and rate-limited NACKs for one RoCE queue pair."""

from typing import Any

import simpy

from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.utils.schedule import to_ns


class RoCESink(PacketSink):
    """Receive one Go-back-N stream of ``size`` bytes, starting at byte zero.

    Days' executor/src/roce.rs uses byte offsets in place of the packet
    sequence numbers in the InfiniBand Architecture Specification, Vol. 1.
    Only in-order data advances ``bytes_delivered``. PacketSink statistics
    include every arrival. ACKs and NACKs echo the triggering attempt's
    send time and CE bit and share the destination host's output link.
    """

    def __init__(
        self, env: simpy.Environment, *, host: Host, size: int,
        ack_every_packets: int = 1, nack_interval: float = 500e-6,
        duplicate_ack: bool = True, ack_size: int = 64,
        rec_arrivals: bool = True, rec_waits: bool = True,
    ) -> None:
        for name, value in (
            ("size", size), ("ack_every_packets", ack_every_packets),
            ("ack_size", ack_size),
        ):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer.")
        if nack_interval < 0:
            raise ValueError("nack_interval must be nonnegative.")
        super().__init__(env, rec_arrivals=rec_arrivals, rec_waits=rec_waits)
        self.host = host
        self.out: Any = host.tx
        self.size = size
        self.ack_every_packets = ack_every_packets
        self.nack_interval_ns = to_ns(nack_interval)
        self.duplicate_ack = duplicate_ack
        self.ack_size = ack_size
        self.bytes_delivered = 0
        self._since_ack = 0
        self._last_nack_ns: int | None = None

    def put(self, packet: Packet) -> simpy.Event:
        """Discard gaps. Every reply restarts the count toward the next ACK."""
        psn = packet.packet_id
        if psn + packet.size > self.size:
            raise ValueError("RoCE packet exceeds the flow size.")
        super().put(packet)
        kind = "roce_ack"
        if psn == self.bytes_delivered:
            self.bytes_delivered += int(packet.size)
            self._last_nack_ns = None  # A new gap may be reported immediately.
            self._since_ack += 1
            if (self._since_ack < self.ack_every_packets
                    and self.bytes_delivered < self.size):
                return self._accepted
        elif psn < self.bytes_delivered:
            if not self.duplicate_ack:
                return self._accepted
        else:
            now = to_ns(self.env.now)
            last = self._last_nack_ns
            if last is not None and now - last < self.nack_interval_ns:
                return self._accepted
            self._last_nack_ns = now
            kind = "roce_nack"

        self._since_ack = 0
        reply = Packet(
            self.env.now, self.ack_size, psn,
            src=packet.dst, dst=packet.src, flow_id=packet.flow_id,
        )
        reply.kind = kind
        reply.ack = self.bytes_delivered
        reply.sent_time = packet.sent_time
        reply.ece = packet.ce
        self.out.put(reply)
        return self._accepted
