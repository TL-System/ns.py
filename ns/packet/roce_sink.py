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

from collections import deque
from typing import Any

import simpy

from ns.flow.nscc import received_units
from ns.flow.swift import Q16
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.utils.schedule import serialization_ns, to_ns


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
        kind = "ack"
        if not self._reserve(packet):
            # A full card refuses even duplicates. It always reports this.
            kind = "resource_nack"
        elif psn == self.bytes_delivered:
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
            kind = "nack"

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

        # The cumulative ACK and the echo of the send time, then whatever the
        # sender's congestion control reads.
        reply.ack = self.bytes_delivered
        reply.sent_time = packet.sent_time
        reply.echo_spray(packet)
        self._inform(reply, packet, kind)
        self.out.put(reply)
        return self._accepted

    def _reserve(self, packet: Packet) -> bool:
        """Make room for an arriving frame, or say that there is none.

        `put` asks before it looks at the frame's offset, and answers False with
        a "resource_nack". This receiver never runs out of room. `SwiftSink` can.
        """
        return True

    def _inform(self, reply: Packet, packet: Packet, kind: str) -> None:
        """Name the reply and add what the sender's congestion control reads.

        `kind` is "ack", "nack" or "resource_nack". The reply's own kind adds the
        protocol as a prefix, and a subclass may replace this method to do so.
        """

        # DCQCN's sender needs the echo of the congestion mark.
        reply.ece = packet.ce

        # HPCC's sender needs the stamps that the data collected.
        if packet.kind == "hpcc_data":
            reply.kind = "hpcc_" + kind
            reply.hops = packet.hops
            reply.int_bytes = packet.int_bytes
            reply.size += packet.int_bytes
        else:
            reply.kind = "roce_" + kind


class SwiftSink(RoCESink):
    """Receive one Swift flow, draining the card at rx_service_rate bits/s.

    **The buffer.** The card keeps every arriving frame in a buffer until the
    application has read it. The application reads one frame at a time, in the
    order of arrival. Even a duplicate or a frame beyond a gap must fit there
    before the card can look at its offset. The buffer has two limits (the
    "pools"), one in frames and one in payload bytes. A frame that would exceed
    either is refused with a resource NACK.

    **No events for reads.** When a frame is admitted, the time at which the
    application will finish it is already known: it starts after the frame ahead
    of it and takes size / rate. The buffer only matters when a frame arrives or
    someone asks how full it is. So the sink does nothing until then, and first
    removes the frames that have been read in the meantime.

    **Ties.** A frame that arrives in the very nanosecond in which the
    application finishes another one comes first: it still finds that one in the
    buffer. A fixed rule keeps the result independent of the order in which
    events of one nanosecond run, and this is the order Days uses.

    **Smoothed fill.** The sender should react to a buffer that stays full, not
    to one short burst. So the sink keeps a moving average of the frames and of
    the bytes in use: new = (1 - a) * old + a * sample, with a sample after each
    admission and each read. The gain a is the sender's `ema_alpha`. Averages and
    gain are Q16.16 fixed-point numbers: integers that count units of 1 / 65536,
    which keeps fractions and gives the same result on every machine.

    **The level.** Replies report `rx_level`, the fuller of the two averages as
    a fraction of its limit, in steps of 1 / 32 rounded down and at most 31. The
    number fits in five bits of a Falcon header.

    Parameters
    ----------
    rx_service_rate: float
        how fast the application reads, in bits/s. Defaults to 100e9.
    rx_packets: int
        most frames in the buffer. Defaults to 64.
    rx_bytes: int or None
        most payload bytes in the buffer, at least one full frame. Defaults to
        None, rx_packets times the sender's MTU.

    The others are those of `RoCESink`.
    """

    # The frames that it accepts. FalconSink has its own.
    _data_kind = "swift_data"

    def __init__(
        self,
        env: simpy.Environment,
        *,
        host: Host,
        size: int,
        rx_service_rate: float = 100e9,
        rx_packets: int = 64,
        rx_bytes: int | None = None,
        ack_every_packets: int = 1,
        nack_interval: float = 500e-6,
        duplicate_ack: bool = True,
        ack_size: int = 64,
        rec_arrivals: bool = True,
        rec_waits: bool = True,
    ) -> None:
        super().__init__(
            env,
            host=host,
            size=size,
            ack_every_packets=ack_every_packets,
            nack_interval=nack_interval,
            duplicate_ack=duplicate_ack,
            ack_size=ack_size,
            rec_arrivals=rec_arrivals,
            rec_waits=rec_waits,
        )

        # The rate must be whole bits/s. 4096 frames is the limit that Days has.
        if host.env is not env:
            raise ValueError("The sink and its host must share an environment.")
        if not rx_service_rate.is_integer() or rx_service_rate <= 0:
            raise ValueError(f"rx_service_rate needs positive whole bits/s, got {rx_service_rate}.")
        if type(rx_packets) is not int or not 1 <= rx_packets <= 4096:
            raise ValueError(f"rx_packets must be an integer from 1 to 4096, got {rx_packets}.")
        if rx_bytes is not None and (type(rx_bytes) is not int or rx_bytes <= 0):
            raise ValueError(f"rx_bytes must be a positive integer, got {rx_bytes}.")

        # How fast the application reads, and the two limits of the buffer.
        self.rx_service_rate = int(rx_service_rate)  # bits/s
        self.rx_packets = rx_packets

        # The sender supplies the default byte limit (0 until then) and its
        # smoothing gain in Q16 (0 means that no sender is connected).
        self.rx_bytes = rx_bytes or 0
        self._weight = 0

        # One entry per frame in the buffer, oldest first, and the bytes in it.
        # Each reservation records when the application finishes reading it.
        self._queue: deque[tuple[int, int]] = deque()  # (finish ns, bytes)
        self._bytes = 0
        self._packets_q16 = 0  # Smoothed packets in use.
        self._bytes_q16 = 0  # Smoothed bytes in use.

    def _sample(self) -> None:
        """Sample both pools after every admission and every release."""

        # `keep` is 1 - a in Q16.
        # The new sample is a whole count. Multiplying by the Q16 gain
        # already gives a Q16 value, so only the old term needs division.
        keep = Q16 - self._weight
        self._packets_q16 = keep * self._packets_q16 // Q16 + self._weight * len(self._queue)
        self._bytes_q16 = keep * self._bytes_q16 // Q16 + self._weight * self._bytes

    def _drain(self, now: int) -> None:
        """Catch up without events. Arrivals precede drains at the same ns."""

        # Remove, oldest first, every frame read before `now` (ns), and take the
        # samples one by one. The strict `<` is the tie rule.
        while self._queue and self._queue[0][0] < now:
            _, size = self._queue.popleft()
            self._bytes -= size
            self._sample()

    @property
    def used_packets(self) -> int:
        """Frames in the buffer. One that is read by this very nanosecond still counts."""
        self._drain(to_ns(self.env.now))
        return len(self._queue)

    @property
    def used_bytes(self) -> int:
        """Payload bytes in the buffer, counted like `used_packets`."""
        self._drain(to_ns(self.env.now))
        return self._bytes

    @property
    def rx_level(self) -> int:
        """Report the fuller pool on Falcon's 32-level scale, from 0 to 31."""
        self._drain(to_ns(self.env.now))

        # average / limit * 32, rounded down. The average is in Q16, so the
        # limit is scaled by Q16 too. A full pool gives 32, which is capped.
        packets = self._packets_q16 * 32 // (self.rx_packets * Q16)
        size = self._bytes_q16 * 32 // (self.rx_bytes * Q16) if self.rx_bytes else 0
        return min(31, max(packets, size))

    def _reserve(self, packet: Packet) -> bool:
        """An arrival needs room in both pools before Go-back-N inspects it."""

        # A SwiftRoCE sender must have set up this sink.
        if packet.kind != self._data_kind or packet.sent_time is None or not self._weight:
            raise ValueError("Connect a SwiftRoCE sender to this SwiftSink with sink=.")

        # Free what has been read, then check both limits. A refused frame takes
        # no room and adds no sample.
        now = to_ns(self.env.now)
        self._drain(now)
        size = int(packet.size)
        if len(self._queue) == self.rx_packets or self._bytes + size > self.rx_bytes:
            return False

        # The application reads one packet at a time. Convert bytes to
        # bits and round the service time up separately for each packet.
        start = self._queue[-1][0] if self._queue else now
        finish = start + serialization_ns(size, self.rx_service_rate)
        self._queue.append((finish, size))
        self._bytes += size
        self._sample()
        return True

    def _inform(self, reply: Packet, packet: Packet, kind: str) -> None:
        """Report the buffer level at arrival, even if the reply has to wait."""
        reply.kind = "swift_" + kind
        reply.rx_level = self.rx_level

        # The reply takes the label too, so it follows a flow that PLB has moved.
        if packet.flow_label is not None:
            reply.flow_label = packet.flow_label


class SelectiveAck(Packet):
    """The triggering byte PSN is packet_id. The 64 SACK bits name byte PSNs.

    SACK stands for selective acknowledgment: besides the cumulative `ack`, the
    reply lists frames that arrived beyond the first gap. A real header has 64
    bits for this; here `sack` is the set of the PSNs whose bit would be 1.
    """

    kind = "roce_selective_ack"
    sack: frozenset[int] = frozenset()

    # For NSCC: the bytes of all frames that the receiver has accepted, in units of 256, rounded up.
    received_units = 0


class SelectiveNack(Packet):
    """Say that one frame arrived trimmed. Its byte PSN is packet_id.

    `reason` is the code of Ultra Ethernet 1.1, table 3-68: 1 if a switch on the way trimmed the
    frame, and 2 if it was the last switch. The mark, the flag `retransmission` and the entropy
    value of the frame come back as well.
    """

    kind = "roce_selective_nack"
    reason = 1


class SelectiveRoCESink(PacketSink):
    """Remember out-of-order packets and ACK every arrival within the window.

    The window spans ``reorder_packets`` frames from the first missing byte
    onward, and as many behind it for late duplicates. A frame outside both gets
    no reply, though the statistics still count it. The sender repairs losses
    after a timeout, using the SACK reports.

    A frame that a switch trimmed is not delivered and not counted. If it lies in
    the window, a NACK asks the sender for this frame at once.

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

        # What an ACK is called in the records. A sender with NSCC changes it, since such an ACK
        # also says how much has arrived and how long it waited here.
        self.ack_kind = SelectiveAck.kind

        # The bytes received in order, and the PSNs of the frames that arrived
        # beyond the first gap.
        self.bytes_delivered = 0
        self._buffered: set[int] = set()

        # The bytes of all accepted frames, also of those beyond a gap. A second copy does not count.
        self.bytes_accepted = 0

        # Set by the sender that takes this sink: one flow per sink.
        self._bound = False

    def put(self, packet: Packet) -> simpy.Event:
        """Advance over contiguous frames, then report up to 64 SACK positions."""
        psn, mtu = packet.packet_id, self.mtu

        # Frames start at multiples of the MTU, and only the last one is short.
        # A trimmed frame has lost its size.
        size = packet.size if packet.trimmed else min(mtu, self.size - psn)
        if not 0 <= psn < self.size or psn % mtu or packet.size != size:
            raise ValueError("Expected an MTU-aligned RoCE frame or the short tail.")
        if not packet.trimmed:
            super().put(packet)

        # Ignore frames too far ahead to remember or too old to matter.
        span = self.reorder_packets * mtu
        if not -span <= psn - self.bytes_delivered < span:
            return self._accepted

        # A trimmed frame serves only for a NACK, even if a copy is here already.
        if packet.trimmed:
            nack = SelectiveNack(
                self.env.now,
                self.ack_size,
                psn,
                src=packet.dst,
                dst=packet.src,
                flow_id=packet.flow_id,
            )
            nack.reason = packet.trimmed
            nack.ece = packet.ce
            nack.retransmission = packet.retransmission
            nack.echo_spray(packet)
            nack.sent_time = packet.sent_time
            self.out.put(nack)
            return self._accepted

        # Keep a new frame, then move the frontier over all frames that are now
        # contiguous. A duplicate from behind changes nothing.
        if psn >= self.bytes_delivered:
            if psn not in self._buffered:
                self.bytes_accepted += int(packet.size)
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
        reply.kind = self.ack_kind
        reply.ack = self.bytes_delivered
        reply.ece = packet.ce
        reply.echo_spray(packet)
        reply.received_units = received_units(self.bytes_accepted)
        reply.retransmission = packet.retransmission

        # Report 64 frame positions, from the first missing byte on. If this
        # frame lies further ahead, slide the range so that it ends with it.
        if self._buffered:
            base = max(self.bytes_delivered, psn - 63 * mtu)
            report = range(base, base + 64 * mtu, mtu)
            reply.sack = frozenset(self._buffered.intersection(report))
        self.out.put(reply)
        return self._accepted
