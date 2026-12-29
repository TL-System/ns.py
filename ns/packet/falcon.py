"""Both ends of Falcon, a reliable transport in the network card, over the hosts of a network.

This follows the Falcon Networking Transport Protocol Specification 1.2.0 (Open Compute Project). Pages and
sections below are those of this document. `ns.flow.falcon` has the rules of the sender: which packet is
lost, and how large the two windows are. This module connects them to the hosts, and has the receiver.

**What travels.** A data packet has two bits. AR asks for an ACK at once, and ER asks for an extended one.
There are three replies:

* `falcon_ack`, the plain ACK: every packet below the base has arrived.
* `falcon_eack`, the extended ACK: also a bitmap of the 128 packets from the base on.
* `falcon_nack`: a packet found no room in the receive buffer.

As in the rest of ns.py, `packet_id` and `ack` count bytes: packet number n starts at byte n * MTU.

**When an ACK leaves.** The receiver does not answer each packet. A packet without AR starts a timer
("coalescing"), and one ACK then answers for all that arrived until it expires. The ACK says when the last
of them left and arrived, so the sender can leave this wait out of the delay (§10.1).

**The buffer** of the receiving card is that of `SwiftSink`, and so are the smoothed levels that replies
report.

**What is left out.** One flow is one connection with one path, and carries data in one direction. There are
no transactions, no encryption, and no Resync packets. The header of a data packet (28 bytes) takes no time
on the wire, as for all RoCE flows in ns.py. Replies have their size.
"""

from collections.abc import Hashable

import simpy

from ns.flow.falcon import BITMAP_BITS, MAX_RX_WINDOW, Falcon, FalconWindow
from ns.flow.flow import Flow
from ns.flow.plb import PLB
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.roce_sink import SwiftSink
from ns.packet.sink import PacketSink
from ns.packet.swift import SwiftRoCE
from ns.utils.schedule import TIMER, ScheduledEvent, call_at, seconds, to_ns
from ns.utils.timer import Timer

# The bytes of each reply in Falcon (Figures 22, 23 and 24).
_REPLY_BYTES = {"falcon_ack": 32, "falcon_eack": 72, "falcon_nack": 40}


class FalconReply(Packet):
    """An ACK or NACK. `ack` is the base in bytes, and `packet_id` names the packet that arrived last.

    Its `sent_time` and `turnaround_ns` belong to that packet too, and so does the flow label.
    """

    # Bit n: the packet base + n has arrived. Only an EACK carries it.
    bitmap = 0

    # A packet was dropped beyond the window since the last ACK (the bit "OWN").
    own = False


class FalconSink(SwiftSink):
    """Receive one Falcon flow. Keep what arrives out of order, and drop what lies beyond the window.

    A `FalconRoCE` sender tells it the size of a packet and the weight of the moving averages.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    host: Host
        the receiving machine, which sends the replies.
    size: int
        the flow size in bytes.
    rx_window: int
        packets from the base on that it accepts, from 1 to 512. Defaults to 512.
    ack_timeout: float
        longest wait of a packet for its ACK in seconds, at least 1 ns. Defaults to 8e-6.
    overhead: int
        bytes that the layers below Falcon add to a reply. Defaults to 62, for Ethernet, IPv6 and UDP.

    The others are those of `SwiftSink` for the receive buffer, and those of `PacketSink`.
    """

    _data_kind = "falcon_data"

    def __init__(
        self,
        env: simpy.Environment,
        *,
        host: Host,
        size: int,
        rx_window: int = MAX_RX_WINDOW,
        ack_timeout: float = 8e-6,
        overhead: int = 62,
        rx_service_rate: float = 100e9,
        rx_packets: int = 64,
        rx_bytes: int | None = None,
        rec_arrivals: bool = True,
        rec_waits: bool = True,
    ) -> None:
        super().__init__(
            env,
            host=host,
            size=size,
            rx_service_rate=rx_service_rate,
            rx_packets=rx_packets,
            rx_bytes=rx_bytes,
            rec_arrivals=rec_arrivals,
            rec_waits=rec_waits,
        )
        if type(rx_window) is not int or not 1 <= rx_window <= MAX_RX_WINDOW:
            raise ValueError(f"rx_window must be an integer from 1 to {MAX_RX_WINDOW}.")
        if ack_timeout < 0 or to_ns(ack_timeout) < 1:
            raise ValueError("ack_timeout must be at least one nanosecond.")
        if type(overhead) is not int or overhead < 0:
            raise ValueError("overhead must be a nonnegative integer byte count.")
        self.rx_window, self.overhead = rx_window, overhead
        self.ack_timeout_ns = to_ns(ack_timeout)

        # The payload of a full packet, which the sender supplies.
        self.mtu = 0

        # The base is the first packet that has not arrived. Bit n of the bitmap stands for the packet
        # base + n, so bit 0 is always 0.
        self._base = self._bitmap = 0
        self._own = False

        # The packet that arrived last, also if it was dropped, and when. Replies tell of it.
        self._last: Packet | None = None
        self._last_ns = 0

        # The coalescing timer, if it runs.
        self._ack_timer: ScheduledEvent | None = None

    def put(self, packet: Packet) -> simpy.Event:
        """Accept or drop a data packet, and answer it now or later (§9.2.2.4)."""
        psn, rest = divmod(packet.packet_id, self.mtu or 1)
        size = min(self.mtu, self.size - packet.packet_id)
        if packet.kind != "falcon_data" or not self.mtu:
            raise ValueError("Connect a FalconRoCE sender to this FalconSink with sink=.")
        if rest or packet.size != size or size <= 0:
            raise ValueError("Expected a whole Falcon frame or the short tail.")
        PacketSink.put(self, packet)

        self._last, self._last_ns = packet, to_ns(self.env.now)
        bit = psn - self._base
        ack_request = packet.ack_request

        # The window comes before the buffer, since a packet that is dropped needs no room.
        if bit < 0 or (bit < self.rx_window and self._bitmap >> bit & 1):
            ack_request = False  # A duplicate. Page 84 ignores its AR, but not ER.
        elif bit >= self.rx_window:
            ack_request = False
            self._own = True
        elif not self._reserve(packet):
            # The NACK is the only answer. It touches neither the timer nor the bit OWN.
            self._reply("falcon_nack")
            return self._accepted
        else:
            # Mark it, and move the base to the next packet that is missing.
            self._bitmap |= 1 << bit
            while self._bitmap & 1:
                self._bitmap >>= 1
                self._base += 1
            self.bytes_delivered = min(self.size, self._base * self.mtu)

        if ack_request or packet.eack_request:
            self._acknowledge(packet.eack_request)
        elif self._ack_timer is None:
            due, key = self._last_ns + self.ack_timeout_ns, self.host.origin.draw()
            self._ack_timer = call_at(self.env, due, self._expire, False, TIMER, key)
        return self._accepted

    def _expire(self, extended: bool) -> None:
        """The coalescing timer: one ACK for all that arrived since it started."""
        self._ack_timer = None
        self._acknowledge(extended)

    def _acknowledge(self, extended: bool) -> None:
        """Send an ACK. It is extended if asked for, if a packet is missing, or with OWN (p. 77)."""
        if self._ack_timer is not None:
            self._ack_timer.cancel()
            self._ack_timer = None
        self._reply("falcon_eack" if extended or self._bitmap or self._own else "falcon_ack")
        self._own = False

    def _reply(self, kind: str) -> None:
        """Hand a reply to the card, with the present state."""
        last = self._last
        assert last is not None
        reply = FalconReply(
            self.env.now,
            _REPLY_BYTES[kind] + self.overhead,
            last.packet_id,
            src=last.dst,
            dst=last.src,
            flow_id=last.flow_id,
        )
        reply.kind, reply.ack = kind, self.bytes_delivered
        if kind == "falcon_eack":
            reply.bitmap = self._bitmap % (1 << BITMAP_BITS)
            reply.own = self._own

        # The times and the label are those of the packet that arrived last. The card adds the time
        # that the reply waits for its turn.
        reply.sent_time = last.sent_time
        reply.turnaround_ns = to_ns(self.env.now) - self._last_ns
        reply.rx_level = self.rx_level
        reply.flow_label = last.flow_label
        reply.echo_spray(last)
        self.out.put(reply)


class FalconRoCE(SwiftRoCE):
    """Send one flow over Falcon. Yield `action` for True on the last ACK, or False if it gave up.

    It needs `cc=Falcon(...)` and a fresh `FalconSink` on the receiving host. Packets may overtake each
    other on the way, for example under spraying or after a move by PLB.

    Parameters
    ----------
    mtu: int
        largest payload of a packet in bytes.
    rto: float
        first and smallest retransmission timeout of a packet in seconds. It must be longer than a round
        trip.
    cc: Falcon
        the settings and the congestion control, a new one for each flow. The sender fills in the flow
        size, the MTU, the smallest timeout and the number of links.
    sink: FalconSink
        the receiver on the other host, a new one for each flow.
    plb: PLB or None
        as in `SwiftRoCE`.

    The others are those of `RoCEPacketGenerator`.
    """

    _data_kind = "falcon_data"
    accepts_reordering = True

    def __init__(
        self,
        env: simpy.Environment,
        flow: Flow,
        *,
        host: Host,
        mtu: int,
        rto: float,
        cc: Falcon,
        sink: FalconSink,
        priority: Hashable | None = None,
        plb: PLB | None = None,
    ) -> None:
        if not isinstance(cc, Falcon) or not isinstance(sink, FalconSink):
            raise ValueError("FalconRoCE needs cc=Falcon(...) and sink=FalconSink(...).")
        if not rto:
            raise ValueError("Falcon needs a positive rto.")
        super().__init__(
            env,
            flow,
            host=host,
            mtu=mtu,
            rto=rto,
            cc=cc,
            sink=sink,
            priority=priority,
            plb=plb,
        )
        sink.mtu = mtu

        # The packets on their way, and all rules about them.
        self._window = FalconWindow(cc, (self.size + mtu - 1) // mtu, plb)

        # Whether the sender gave up, and how many packets were found lost before their timeout.
        self.exhausted = False
        self.early_retransmissions = 0

        # The time of the one timer in ns, or None. It stands for the timers of all packets.
        self._due_ns: int | None = None

    def _blocked(self) -> bool:
        """The windows decide, for new and for repeated packets."""
        return self._window.choice() is None

    def _point(self) -> None:
        """Set the offset of the packet that would leave now, for the card and for `next_frame`."""
        choice = self._window.choice()
        self.next_psn = self.bytes_emitted if choice is None else choice[0] * self.mtu

    def _count_frame(self, packet: Packet) -> None:
        """Note the departure, and set the two bits."""
        frame = self._window.on_frame(self._last_frame_ns)
        assert frame[0] * self.mtu == packet.packet_id
        packet.ack_request, packet.eack_request = frame[1:]
        self._point()

    def _in_flight(self) -> bool:
        """Every departure can change the time of the timer, so `next_frame` always looks at it."""
        return False

    def _restart(self) -> None:
        """Set the timer to the earliest time at which a packet can be lost or a probe is due."""
        due = self._window.due_ns()
        timer = self.timer
        if due is None:
            if timer is not None and not timer.stopped:
                timer.stop()
        elif timer is None or timer.stopped or due != self._due_ns:
            # A time in the past is due at once.
            delay = seconds(max(0, due - to_ns(self.env.now)))
            if timer is None:
                self.timer = Timer(
                    self.env, self.flow.fid, self._timeout, delay, origin=self.host.origin
                )
            else:
                timer.restart(delay)
        self._due_ns = due

    def _settle(self, now: int) -> None:
        """Finish a reply or the timer: end the flow, or decide when to send next."""
        window = self._window
        self.snd_una = min(self.size, window.base * self.mtu)
        self.exhausted = window.failed
        self.timeouts = window.timeouts
        self.early_retransmissions = window.early_retransmissions
        self._point()
        if self.exhausted or self.snd_una == self.size:
            # Leave the card, and drop the tick and the timer.
            if self.waiting:
                self.waiting = False
                self.host.tx.set_waiting(self)
            if self._pacer is not None:
                self._pacer.cancel()
                self._pacer = None
            if self.timer is not None:
                self.timer.cancel()
            self.action.succeed(not self.exhausted)
        else:
            self._decide(now)
            self._restart()
        self.host.tx.reconsider(now)

    def _timeout(self, _: int) -> None:
        """The timer: RACK, the timeouts and the probe."""
        now = to_ns(self.env.now)
        self._window.on_timer(now)
        self._settle(now)

    def put(self, packet: Packet) -> None:
        """Take an ACK or NACK. The four times are those of `SwiftRoCE.put`."""
        if (
            not isinstance(packet, FalconReply)
            or packet.ack is None
            or packet.sent_time is None
            or packet.turnaround_ns is None
        ):
            raise ValueError("Falcon needs the replies of a FalconSink.")

        # After the end, late replies change nothing.
        if self.exhausted or self.snd_una == self.size:
            return

        now = to_ns(self.env.now)
        self._window.on_reply(
            now,
            base=(packet.ack + self.mtu - 1) // self.mtu,
            sent_ns=to_ns(packet.sent_time),
            turnaround_ns=packet.turnaround_ns,
            rx_level=packet.rx_level,
            bitmap=packet.bitmap if packet.kind == "falcon_eack" else None,
            own=packet.own,
            nack=packet.kind == "falcon_nack",
        )

        # Packets that leave from now on take the path of the present label.
        if self.plb is not None:
            assert self._labels is not None
            self.flow_label = self._labels.after(self.plb.moves)
        self._settle(now)
