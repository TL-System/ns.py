"""Selective retransmission from Ultra Ethernet 1.0.2, §§3.5.11–12.

Like Days' executor/src/roce_selective.rs, this applies the rules to a
RoCE flow with one fixed timeout per flow and no packet trimming.
"""

from typing import Any

import simpy

from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink


class SelectiveAck(Packet):
    """The triggering byte PSN is packet_id. The 64 SACK bits name byte PSNs."""

    kind = "roce_selective_ack"
    sack: frozenset[int] = frozenset()


class SelectiveRoCESink(PacketSink):
    """Remember out-of-order packets and ACK every arrival within the window."""

    def __init__(
        self, env: simpy.Environment, *, host: Host, size: int, mtu: int,
        reorder_packets: int = 64, ack_size: int = 64,
        rec_arrivals: bool = True, rec_waits: bool = True,
    ) -> None:
        for name, value in (("size", size), ("mtu", mtu)):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer byte count.")
        if type(reorder_packets) is not int or not 1 <= reorder_packets <= 32_640:
            raise ValueError("reorder_packets must be an integer from 1 to 32640.")
        if type(ack_size) is not int or ack_size < 32:
            raise ValueError("Selective ack_size must be at least 32 whole bytes.")
        super().__init__(env, rec_arrivals=rec_arrivals, rec_waits=rec_waits)
        self.host, self.size, self.mtu = host, size, mtu
        self.reorder_packets, self.ack_size = reorder_packets, ack_size
        self.out: Any = host.tx
        self.bytes_delivered = 0
        self._expected = 0  # Packet number, including a short tail as one packet.
        self._buffered: set[int] = set()

    def put(self, packet: Packet) -> simpy.Event:
        """Close the contiguous prefix, then report a slice containing the trigger."""
        psn, mtu = packet.packet_id, self.mtu
        if (not 0 <= psn < self.size or psn % mtu
                or packet.size != min(mtu, self.size - psn)):
            raise ValueError("Expected an MTU-aligned RoCE frame or the short tail.")
        super().put(packet)
        number = psn // mtu
        if not -self.reorder_packets <= number - self._expected < self.reorder_packets:
            return self._accepted
        if number >= self._expected:
            self._buffered.add(number)
            while self._expected in self._buffered:
                self._buffered.remove(self._expected)
                self._expected += 1
            self.bytes_delivered = min(self.size, self._expected * mtu)

        reply = SelectiveAck(
            self.env.now, self.ack_size, psn,
            src=packet.dst, dst=packet.src, flow_id=packet.flow_id,
        )
        reply.ack = self.bytes_delivered
        reply.ece = packet.ce
        if self._buffered:
            base = max(self._expected, number - 63)
            reply.sack = frozenset(
                i * mtu for i in range(base, base + 64) if i in self._buffered
            )
        self.out.put(reply)
        return self._accepted
