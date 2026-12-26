"""Go-back-N with one pacing tick and one retransmission timer per sender."""

from collections.abc import Callable, Hashable

import simpy

from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.roce_sink import RoCESink
from ns.utils.schedule import TIMER, call_at, seconds, serialization_ns, to_ns
from ns.utils.timer import Timer


class RoCEPacketGenerator:
    """Send one finite RoCE flow through a shared host card.

    This models reliable connections from the InfiniBand Architecture
    Specification, Vol. 1 and Annex A17. As in Days' scalar/qp.rs, PSNs
    count bytes instead of packets. Each offset determines the frame size,
    so recovery needs just three offsets and no record of sent packets.
    The fixed rate defaults to the card's bits/s. A zero byte window is
    unlimited. Set rto to zero seconds for NACK-only recovery.

    Pass the destination sink to check the pair and register both ends,
    or wire the receiver yourself. Yield ``action`` for the final ACK.
    """

    def __init__(
        self, env: simpy.Environment, flow: Flow, *, host: Host, mtu: int,
        rto: float, rate: float | None = None, window: int = 0,
        priority: Hashable | None = None, sink: RoCESink | None = None,
    ) -> None:
        if type(flow.size) is not int or flow.size <= 0:
            raise ValueError("RoCE needs a positive integer flow size in bytes.")
        if flow.start_time is not None and flow.start_time < 0:
            raise ValueError("start_time must be nonnegative.")
        if flow.finish_time is not None:
            raise ValueError("RoCE takes a byte size and has no finish_time.")
        if type(mtu) is not int or mtu <= 0:
            raise ValueError("mtu must be a positive integer byte count.")
        bps = host.rate if rate is None else rate
        if not bps.is_integer() or bps <= 0:
            name = "The host rate" if rate is None else "rate"
            raise ValueError(f"{name} must be a positive whole number of bits/s.")
        if rto < 0 or (rto and to_ns(rto) == 0):
            raise ValueError("rto must be zero or at least one nanosecond.")
        if type(window) is not int or window < 0:
            raise ValueError("window must be a nonnegative integer byte count.")
        if host.pfc is not None and (host.pfc.priority is None) != (priority is None):
            raise ValueError("Pass priority= exactly when host.pfc.priority is set.")
        if sink is not None:
            if sink.size != flow.size:
                raise ValueError("Both ends must agree on the flow size.")
            if rto and not sink.duplicate_ack:
                raise ValueError("A nonzero rto requires duplicate_ack.")
            # Only the first byte of the frame earning the ACK has to fit.
            last = (flow.size - 1) // mtu
            first_ack_psn = min(last, sink.ack_every_packets - 1) * mtu
            if not rto and window and window <= first_ack_psn:
                raise ValueError("The window must reach an ACK when rto is zero.")

        self.env, self.flow, self.host = env, flow, host
        self.size, self.mtu, self.rate = flow.size, mtu, int(bps)
        self.rto_ns, self.window = to_ns(rto), window
        self.priority = flow.fid if priority is None else priority
        self.action = env.event()
        self.on_frame: Callable[[Packet], None] | None = None
        self.snd_una = 0        # First unacknowledged byte.
        self.next_psn = 0       # Next byte to send, possibly a retry.
        self.bytes_emitted = 0  # First byte never sent.
        self.retransmissions = self.timeouts = 0
        self.timer: Timer | None = None
        self.waiting = False
        self._tick_pending = True
        start = max(to_ns(env.now), to_ns(flow.start_time or 0))
        self._last_frame_ns = start
        self.place = host.tx.register(self)
        host.senders[flow.fid] = self
        if sink is not None:
            sink.host.receivers[flow.fid] = sink
        host.next_packet_id()  # Days reserves one ID for the pacing timer token.
        call_at(env, start, self._tick, start, TIMER, host.origin.draw())

    @property
    def frame_bytes(self) -> int:
        """The card can check credit before asking for a frame."""
        return min(self.mtu, self.size - self.next_psn)

    def _decide(self, by_ns: int, *, sent: bool = False) -> None:
        """Wait at the card if due by then, otherwise keep one pacing tick."""
        if self.next_psn == self.size or (
            self.window and self.next_psn - self.snd_una >= self.window
        ):
            waiting = False
        elif self._tick_pending or (self.waiting and not sent):
            return
        else:
            turn = self._last_frame_ns
            if self.bytes_emitted:
                # Pace in whole MTUs, converting bytes to bits at the current rate.
                turn += serialization_ns(self.mtu, self.rate)
            waiting = turn <= by_ns
            if not waiting:
                self._tick_pending = True
                call_at(self.env, turn, self._tick, turn, TIMER, self.host.origin.draw())

        # At line rate the sender can keep its place across consecutive frames.
        if waiting != self.waiting:
            self.waiting = waiting
            self.host.tx.set_waiting(self)

    def _tick(self, now: int) -> None:
        """Recheck the rate when the tick fires, after same-time arrivals."""
        self._tick_pending = False
        self._decide(now)
        self.host.tx.reconsider()

    def next_frame(self, end_ns: int) -> Packet:
        """Build one frame now. The card is busy until end_ns."""
        psn, size = self.next_psn, self.frame_bytes
        packet = Packet(
            self.env.now, size, psn,
            src=self.flow.src, dst=self.flow.dst, flow_id=self.flow.fid,
        )
        packet.kind = "roce_data"
        packet.uid = self.host.next_packet_id()
        packet.sent_time = self.env.now
        packet.ect = True
        first_outstanding = self.snd_una == self.bytes_emitted
        self.next_psn += size
        if psn < self.bytes_emitted:
            self.retransmissions += 1
        else:
            self.bytes_emitted = self.next_psn
        self._last_frame_ns = to_ns(self.env.now)
        self._decide(end_ns, sent=True)
        if first_outstanding:
            self._restart()
        if self.on_frame is not None:
            self.on_frame(packet)
        return packet

    def _restart(self) -> None:
        """Time the oldest outstanding byte, even while a replay waits."""
        if not self.rto_ns:
            return
        if self.snd_una == self.bytes_emitted:
            if self.timer is not None:
                self.timer.stop()
        elif self.timer is None:
            self.timer = Timer(
                self.env, self.flow.fid, self._timeout, seconds(self.rto_ns),
                origin=self.host.origin,
            )
        else:
            self.timer.restart(seconds(self.rto_ns))

    def _timeout(self, _: int) -> None:
        self.timeouts += 1
        self.next_psn = self.snd_una
        self._decide(to_ns(self.env.now))
        self._restart()
        self.host.tx.reconsider()

    def put(self, packet: Packet) -> None:
        """Advance cumulatively. A NACK at the frontier also requests replay."""
        ack = packet.ack
        if ack is None or ack > self.bytes_emitted:
            raise ValueError("RoCE feedback must acknowledge sent bytes.")
        nack = packet.kind == "roce_nack"
        if ack < self.snd_una or (ack == self.snd_una and not nack):
            return
        self.snd_una = ack
        # An older copy may carry the ACK past a rewound cursor.
        self.next_psn = ack if nack else max(ack, self.next_psn)
        self._decide(to_ns(self.env.now))
        self._restart()
        self.host.tx.reconsider()
        if ack == self.size:
            self.action.succeed()
