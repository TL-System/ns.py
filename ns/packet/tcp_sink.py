"""The receiving end of a TCP connection, which answers data with ACKs.

It is the partner of `TCPPacketGenerator`. Data may arrive out of order or
twice, because packets get lost and are sent again. The sink records which byte
ranges it has, and every time a packet arrives it sends back an acknowledgment
(ACK) that names the first byte still missing. Such an ACK is "cumulative": it
covers every byte before that number.

Many real receivers use "delayed ACKs": they answer only every other segment,
or wait a little. This one does not. Each arrival is answered at once.
"""

from typing import Any

import simpy

from ns.flow.flow import ACK_ID_OFFSET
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

    Days, a simulator written in Rust, echoes each packet's CE on its immediate
    ACK, including duplicates and out-of-order arrivals. ACKs themselves are
    never ECN-capable. (ECN, explicit congestion notification, lets a switch set
    a "congestion experienced", or CE, mark on a packet instead of dropping it.)

    With a host, put this sink in ``host.receivers[fid]``. ACKs join its
    transmit queue under the data flow ID. Standalone ACKs use fid + 10000.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    rec_arrivals, absolute_arrivals, rec_waits, rec_flow_ids, debug: bool
        what to record, as in `PacketSink`. All default to True, except debug.
    element_id: int
        a label for this sink, stored as `ele_id`. Defaults to 0.
    host: Host or None
        the machine the sink runs on. Defaults to None: connect `out` yourself,
        to the path that leads back to the sender.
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
        super().__init__(env, rec_arrivals, absolute_arrivals, rec_waits, rec_flow_ids, debug)

        # The byte ranges received so far, as [start, end) pairs: sorted, and
        # merged where they touch. `end` is the first byte after the range.
        self.recv_buffer = []

        # RCV.NXT is the first missing byte, also the application-delivery frontier.
        self.next_seq_expected = 0

        # Where ACKs go. With a host, its transmit queue.
        self.out: Any = host.tx if host is not None else None

        # What to add to the data flow ID to get the ACK's flow ID.
        self._ack_offset = 0 if host is not None else ACK_ID_OFFSET

        self.ele_id = element_id

    @property
    def bytes_delivered(self) -> int:
        """Unique in-order application bytes; buffered data beyond a gap waits."""
        return self.next_seq_expected

    def packet_arrived(self, packet: Packet) -> None:
        """Merge this byte interval with sorted overlapping or adjacent ranges."""

        # A data packet's ID is the sequence number of its first byte.
        self.recv_buffer.append([packet.packet_id, packet.packet_id + packet.size])

        self.recv_buffer.sort()

        # Sweep from the lowest start, joining each range to the one before it
        # if they overlap or touch.
        merged_stats = []
        for start, end in self.recv_buffer:
            if merged_stats and start <= merged_stats[-1][1]:
                merged_stats[-1][1] = max(merged_stats[-1][1], end)
            else:
                merged_stats.append([start, end])

        self.recv_buffer = merged_stats

    def put(self, packet: Packet) -> simpy.Event:
        """Accept the data and send an ACK, even for a duplicate segment.

        The network calls this for each data packet that arrives.
        """

        # Record arrival statistics, then the bytes themselves.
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
            # The ID of the data packet that caused this ACK, not the ACK number.
            packet_id=packet.packet_id,
            flow_id=packet.flow_id + self._ack_offset,
        )

        # The cumulative ACK number: the first byte still missing.
        acknowledgment.ack = self.next_seq_expected

        # As in Days, only a sender that asked for marks (DCTCP) hears of them.
        acknowledgment.ece = packet.ect and packet.ce

        # A sprayed flow with feedback needs to know which entropy value (the
        # number that picked the path) met congestion, so echo it. Set it only
        # if there is one: `Packet` already reads as None, and one more attribute
        # on every ACK would slow down every TCP run.
        if packet.spray_value is not None:
            acknowledgment.spray_value = packet.spray_value

        # Echo when this attempt was sent, so that the sender can time the round
        # trip.
        acknowledgment.sent_time = packet.sent_time

        # With no delay on the way back, this reaches the sender right here.
        self.out.put(acknowledgment)

        return self._accepted
