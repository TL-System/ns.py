"""Go-back-N and selective receivers for a single RoCE flow."""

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
    For HPCC, both directions carry the forward path's stamps. Only the
    payload advances the byte frontier, including on a short final frame.
    """

    def __init__(
        self,
        env: simpy.Environment,
        *,
        host: Host,
        size: int,
        ack_every_packets: int = 1,
        nack_interval: float = 500e-6,
        duplicate_ack: bool = True,
        ack_size: int = 64,
        rec_arrivals: bool = True,
        rec_waits: bool = True,
    ) -> None:
        for name, value in (
            ("size", size),
            ("ack_every_packets", ack_every_packets),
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
        size = packet.size - packet.int_bytes
        if packet.kind == "hpcc_data" and not packet.hops:
            raise ValueError("Enable telemetry=True at every HPCC switch output.")
        if psn + size > self.size:
            raise ValueError("RoCE packet exceeds the flow size.")
        super().put(packet)
        kind = "roce_ack"
        if psn == self.bytes_delivered:
            self.bytes_delivered += int(size)
            self._last_nack_ns = None  # A new gap may be reported immediately.
            self._since_ack += 1
            if self._since_ack < self.ack_every_packets and self.bytes_delivered < self.size:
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
            self.env.now,
            self.ack_size,
            psn,
            src=packet.dst,
            dst=packet.src,
            flow_id=packet.flow_id,
        )
        if packet.kind == "hpcc_data":
            reply.kind = "hpcc_ack" if kind == "roce_ack" else "hpcc_nack"
            reply.hops = packet.hops
            reply.acknowledged_bytes = int(size)
            reply.int_bytes = packet.int_bytes
            reply.size += packet.int_bytes
        else:
            reply.kind = kind
        reply.ack = self.bytes_delivered
        reply.sent_time = packet.sent_time
        reply.ece = packet.ce
        self.out.put(reply)
        return self._accepted


class SelectiveAck(Packet):
    """The triggering byte PSN is packet_id. The 64 SACK bits name byte PSNs."""

    kind = "roce_selective_ack"
    sack: frozenset[int] = frozenset()


class SelectiveRoCESink(PacketSink):
    """Remember out-of-order packets and ACK every arrival within the window."""

    def __init__(
        self,
        env: simpy.Environment,
        *,
        host: Host,
        size: int,
        mtu: int,
        reorder_packets: int = 64,
        ack_size: int = 64,
        rec_arrivals: bool = True,
        rec_waits: bool = True,
    ) -> None:
        for name, value in (("size", size), ("mtu", mtu)):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer byte count.")
        if type(reorder_packets) is not int or not 1 <= reorder_packets <= 32_640:
            raise ValueError("reorder_packets must be an integer from 1 to 32640.")
        if type(ack_size) is not int or ack_size < 32:
            raise ValueError("Selective ack_size must be at least 32 whole bytes.")
        if host.env is not env:
            raise ValueError("The sink and host must share an environment.")
        super().__init__(env, rec_arrivals=rec_arrivals, rec_waits=rec_waits)
        self.host, self.size, self.mtu = host, size, mtu
        self.reorder_packets, self.ack_size = reorder_packets, ack_size
        self.out: Any = host.tx
        self.bytes_delivered = 0
        self._buffered: set[int] = set()
        self._bound = False

    def put(self, packet: Packet) -> simpy.Event:
        """Advance over contiguous frames, then report up to 64 SACK positions."""
        psn, mtu = packet.packet_id, self.mtu
        if not 0 <= psn < self.size or psn % mtu or packet.size != min(mtu, self.size - psn):
            raise ValueError("Expected an MTU-aligned RoCE frame or the short tail.")
        super().put(packet)
        span = self.reorder_packets * mtu
        if not -span <= psn - self.bytes_delivered < span:
            return self._accepted
        if psn >= self.bytes_delivered:
            self._buffered.add(psn)
            while self.bytes_delivered in self._buffered:
                self._buffered.remove(self.bytes_delivered)
                self.bytes_delivered = min(self.size, self.bytes_delivered + mtu)

        reply = SelectiveAck(
            self.env.now,
            self.ack_size,
            psn,
            src=packet.dst,
            dst=packet.src,
            flow_id=packet.flow_id,
        )
        reply.ack = self.bytes_delivered
        reply.ece = packet.ce
        if self._buffered:
            base = max(self.bytes_delivered, psn - 63 * mtu)
            report = range(base, base + 64 * mtu, mtu)
            reply.sack = frozenset(self._buffered.intersection(report))
        self.out.put(reply)
        return self._accepted
