"""Go-back-N and selective receivers for a single RoCE flow.

A RoCE flow is a stream of bytes, cut into frames (packets) of at most one MTU
(maximum transmission unit) of payload. The receiver tells the sender what has
arrived with an ACK (acknowledgment), and with Go-back-N that something is
missing with a NACK (negative acknowledgment). Replies are sent back through the
receiving host's network card.

The two receivers differ in what they do after a loss. "Go-back-N" throws away
everything after the gap, and the sender sends it all again. "Selective"
recovery keeps what arrived, and the sender repeats only the missing frames.
"""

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
    A packet's ``packet_id`` is thus the offset of its first byte.

    Only in-order data advances ``bytes_delivered``. PacketSink statistics
    include every arrival. ACKs and NACKs echo the triggering attempt's
    send time and CE bit (the congestion mark) and share the destination
    host's output link.

    For HPCC, both directions carry the forward path's stamps. Only the
    payload advances the byte frontier (the first byte still missing),
    including on a short final frame.

    What an arriving frame earns:

    * The next byte in order: an ACK, but only every ``ack_every_packets``
      frames and at the last byte of the flow. Otherwise nothing.
    * A duplicate (bytes that already arrived): an ACK at once, or nothing if
      ``duplicate_ack`` is False.
    * A gap (bytes before it are missing): the frame is discarded. A NACK
      names the missing byte, or nothing if one was sent for this gap less
      than ``nack_interval`` ago.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    host: Host
        the receiving machine, which sends the replies.
    size: int
        the flow size in bytes, positive. The sender must agree.
    ack_every_packets: int
        in-order frames per ACK. Defaults to 1.
    nack_interval: float
        the least time in seconds between NACKs for one gap. Defaults to 500e-6.
    duplicate_ack: bool
        whether to answer duplicates. Defaults to True.
    ack_size: int
        size of a reply in bytes, before any telemetry. Defaults to 64.
    rec_arrivals, rec_waits: bool
        what to record, as in `PacketSink`. Both default to True.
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

        # Replies leave through the host's transmit queue.
        self.host = host
        self.out: Any = host.tx

        # The settings, with the interval in ns and sizes in bytes.
        self.size = size
        self.ack_every_packets = ack_every_packets
        self.nack_interval_ns = to_ns(nack_interval)
        self.duplicate_ack = duplicate_ack
        self.ack_size = ack_size

        # The bytes received in order, which is also the next byte expected.
        self.bytes_delivered = 0

        # In-order frames since the last reply, and when the current gap was
        # last reported (ns, None if it was not).
        self._since_ack = 0
        self._last_nack_ns: int | None = None

    def put(self, packet: Packet) -> simpy.Event:
        """Discard gaps. Every reply restarts the count toward the next ACK."""

        # The PSN (packet sequence number) is the offset of the first byte.
        # Telemetry bytes are on the wire but are not part of the stream.
        psn = packet.packet_id
        size = packet.size - packet.int_bytes
        if packet.kind == "hpcc_data" and not packet.hops:
            raise ValueError("Enable telemetry=True at every HPCC switch output.")
        if psn + size > self.size:
            raise ValueError("RoCE packet exceeds the flow size.")

        # Record every arrival, whether or not the bytes are accepted.
        super().put(packet)

        # Decide between silence, an ACK and a NACK.
        kind = "roce_ack"
        if psn == self.bytes_delivered:
            # In order. Stay silent until enough frames have gathered, but
            # always answer the frame that completes the flow.
            self.bytes_delivered += int(size)
            self._last_nack_ns = None  # A new gap may be reported immediately.
            self._since_ack += 1
            if self._since_ack < self.ack_every_packets and self.bytes_delivered < self.size:
                return self._accepted
        elif psn < self.bytes_delivered:
            # A duplicate, which suggests that an ACK was lost or came too late.
            # Without a reply, a lost final ACK would never be repeated.
            if not self.duplicate_ack:
                return self._accepted
        else:
            # A gap. Frames behind a lost one keep arriving, and one NACK is
            # enough for all of them, so space the NACKs out.
            now = to_ns(self.env.now)
            last = self._last_nack_ns
            if last is not None and now - last < self.nack_interval_ns:
                return self._accepted
            self._last_nack_ns = now
            kind = "roce_nack"

        # A reply travels back, naming the frame that caused it.
        self._since_ack = 0
        reply = Packet(
            self.env.now,
            self.ack_size,
            psn,
            src=packet.dst,
            dst=packet.src,
            flow_id=packet.flow_id,
        )

        # HPCC's sender needs the stamps that the data collected.
        if packet.kind == "hpcc_data":
            reply.kind = "hpcc_ack" if kind == "roce_ack" else "hpcc_nack"
            reply.hops = packet.hops
            reply.int_bytes = packet.int_bytes
            reply.size += packet.int_bytes
        else:
            reply.kind = kind

        # The cumulative ACK, and the echoes of send time and congestion mark.
        reply.ack = self.bytes_delivered
        reply.sent_time = packet.sent_time
        reply.ece = packet.ce
        self.out.put(reply)
        return self._accepted


class SelectiveAck(Packet):
    """The triggering byte PSN is packet_id. The 64 SACK bits name byte PSNs.

    SACK stands for selective acknowledgment: besides the cumulative `ack`, the
    reply lists frames that arrived beyond the first gap. A real header has 64
    bits for this; here `sack` is the set of the PSNs whose bit would be 1.
    """

    kind = "roce_selective_ack"
    sack: frozenset[int] = frozenset()


class SelectiveRoCESink(PacketSink):
    """Remember out-of-order packets and ACK every arrival within the window.

    The window spans ``reorder_packets`` frames from the first missing byte
    onward, and as many behind it for late duplicates. A frame outside both gets
    no reply, though the statistics still count it. There are no NACKs here: the
    sender repairs losses after a timeout, using the SACK reports.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    host: Host
        the receiving machine, which sends the replies.
    size: int
        the flow size in bytes, positive.
    mtu: int
        payload bytes of a full frame, positive. The sender takes it from here.
    reorder_packets: int
        the window in frames, from 1 to 32640. Defaults to 64.
    ack_size: int
        size of a reply in bytes, at least 32. Defaults to 64.
    rec_arrivals, rec_waits: bool
        what to record, as in `PacketSink`. Both default to True.
    """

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

        # The settings, with sizes in bytes. Replies leave through the card.
        self.host, self.size, self.mtu = host, size, mtu
        self.reorder_packets, self.ack_size = reorder_packets, ack_size
        self.out: Any = host.tx

        # The bytes received in order, and the PSNs of the frames that arrived
        # beyond the first gap.
        self.bytes_delivered = 0
        self._buffered: set[int] = set()

        # Set by the sender that takes this sink: one flow per sink.
        self._bound = False

    def put(self, packet: Packet) -> simpy.Event:
        """Advance over contiguous frames, then report up to 64 SACK positions."""
        psn, mtu = packet.packet_id, self.mtu

        # Frames start at multiples of the MTU, and only the last one is short.
        if not 0 <= psn < self.size or psn % mtu or packet.size != min(mtu, self.size - psn):
            raise ValueError("Expected an MTU-aligned RoCE frame or the short tail.")
        super().put(packet)

        # Ignore frames too far ahead to remember or too old to matter.
        span = self.reorder_packets * mtu
        if not -span <= psn - self.bytes_delivered < span:
            return self._accepted

        # Keep a new frame, then move the frontier over all frames that are now
        # contiguous. A duplicate from behind changes nothing.
        if psn >= self.bytes_delivered:
            self._buffered.add(psn)
            while self.bytes_delivered in self._buffered:
                self._buffered.remove(self.bytes_delivered)
                self.bytes_delivered = min(self.size, self.bytes_delivered + mtu)

        # Every frame in the window is answered, duplicates included.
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

        # Report 64 frame positions, from the first missing byte on. If this
        # frame lies further ahead, slide the range so that it ends with it.
        if self._buffered:
            base = max(self.bytes_delivered, psn - 63 * mtu)
            report = range(base, base + 64 * mtu, mtu)
            reply.sack = frozenset(self._buffered.intersection(report))
        self.out.put(reply)
        return self._accepted
