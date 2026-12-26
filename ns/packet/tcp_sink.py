"""
Implements a TCPSink, designed to send ack packets back to the
TCPPacketGenerator.
"""

from typing import Any

import simpy

from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink


class TCPSink(PacketSink):
    """Receive one TCP connection and immediately acknowledge contiguous bytes.

    Data sequences start at byte zero. Overlaps and duplicate attempts share a
    single receive range, so they cannot deliver application bytes twice.
    Inherited PacketSink counters and delay samples still describe physical
    arrivals, including retransmissions; ``bytes_delivered`` counts the unique
    contiguous application prefix. No receive-window or delayed-ACK model is used.
    Days echoes each packet's CE on its immediate ACK, including duplicates
    and out-of-order arrivals. ACKs themselves are never ECN-capable.
    With a host, put this sink in ``host.receivers[fid]``. ACKs join its
    transmit queue under the data flow ID. Standalone ACKs use fid + 10000.
    """

    def __init__(
        self,
        env: simpy.Environment,
        rec_arrivals: bool = True,
        absolute_arrivals: bool = True,
        rec_waits: bool = True,
        rec_flow_ids: bool = True,
        debug: bool = False,
        element_id: int = 0,
        *,
        host: Host | None = None,
    ) -> None:
        super().__init__(
            env, rec_arrivals, absolute_arrivals, rec_waits, rec_flow_ids, debug
        )
        self.recv_buffer = []
        # RCV.NXT is the first missing byte, also the application-delivery frontier.
        self.next_seq_expected = 0
        self.out: Any = host.tx if host is not None else None
        self._ack_offset = 0 if host is not None else 10000
        self.ele_id = element_id

    @property
    def bytes_delivered(self) -> int:
        """Unique in-order application bytes; buffered data beyond a gap waits."""
        return self.next_seq_expected

    def packet_arrived(self, packet: Packet) -> None:
        """Merge this byte interval with sorted overlapping or adjacent ranges."""

        self.recv_buffer.append([packet.packet_id, packet.packet_id + packet.size])

        self.recv_buffer.sort()

        merged_stats = []
        for start, end in self.recv_buffer:
            if merged_stats and start <= merged_stats[-1][1]:
                merged_stats[-1][1] = max(merged_stats[-1][1], end)
            else:
                merged_stats.append([start, end])
        self.recv_buffer = merged_stats

    def put(self, packet: Packet) -> simpy.Event:
        """Accept the data and send an ACK, even for a duplicate segment."""
        super().put(packet)

        self.packet_arrived(packet)
        # Only a range touching the current frontier can close its next gap.
        # Retaining the merged [0, frontier) prefix also absorbs late duplicates.
        frontier = self.next_seq_expected
        for start, end in self.recv_buffer:
            if start > frontier:
                break
            frontier = max(frontier, end)
        self.next_seq_expected = frontier

        # a TCP sink needs to send ack packets back to the TCP packet generator
        assert self.out is not None
        assert isinstance(packet.flow_id, int)  # TCP flow IDs are numeric.

        acknowledgment = Packet(
            # Keep the original latency timestamp independent of the RTT echo.
            packet.time,
            size=40,  # default size of the ack packet
            packet_id=packet.packet_id,
            flow_id=packet.flow_id + self._ack_offset,
        )

        acknowledgment.ack = self.next_seq_expected
        acknowledgment.ece = packet.ce
        acknowledgment.sent_time = packet.sent_time
        # BBR uses these echoed fields for its separate delivery-rate sampler.
        acknowledgment.delivered_time = packet.delivered_time
        acknowledgment.first_sent_time = packet.first_sent_time
        acknowledgment.delivered = packet.delivered
        acknowledgment.lost = packet.lost
        acknowledgment.is_app_limited = packet.is_app_limited

        self.out.put(acknowledgment)
        return self._accepted
