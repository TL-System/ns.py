"""Go-back-N with one pacing tick and one retransmission timer per sender."""

from collections.abc import Callable, Hashable

import simpy

from ns.flow.dcqcn import DCQCN
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.roce_sink import RoCESink
from ns.utils.schedule import (
    TIMER, ScheduledEvent, call_at, seconds, serialization_ns, to_ns,
)
from ns.utils.timer import Timer


class RoCEPacketGenerator:
    """Send one finite RoCE flow through a shared host card.

    This models reliable connections from the InfiniBand Architecture
    Specification, Vol. 1 and Annex A17. As in Days' scalar/qp.rs, PSNs
    count bytes instead of packets. Each offset determines the frame size,
    so recovery needs just three offsets and no record of sent packets.
    The fixed rate defaults to the card's bits/s. Pass a fresh DCQCN as
    ``cc`` to pace from ECN echoes on ACKs and NACKs. A zero byte window
    is unlimited. With ``variable_window``, the window scales with the
    controller's rate. Set rto to zero seconds for NACK-only recovery.

    Pass the destination sink to check the pair and register both ends,
    or wire the receiver yourself. Yield ``action`` for the final ACK.
    """

    def __init__(
        self, env: simpy.Environment, flow: Flow, *, host: Host, mtu: int,
        rto: float, rate: float | None = None, window: int = 0,
        priority: Hashable | None = None, sink: RoCESink | None = None,
        cc: DCQCN | None = None, variable_window: bool = False,
    ) -> None:
        if type(flow.size) is not int or flow.size <= 0:
            raise ValueError("RoCE needs a positive integer flow size in bytes.")
        if flow.start_time is not None and flow.start_time < 0:
            raise ValueError("start_time must be nonnegative.")
        if flow.finish_time is not None:
            raise ValueError("RoCE takes a byte size and has no finish_time.")
        if type(mtu) is not int or mtu <= 0:
            raise ValueError("mtu must be a positive integer byte count.")
        if cc is not None:
            if rate is not None:
                raise ValueError("Set the initial rate on the DCQCN controller.")
            rate = cc.rate
        bps = host.rate if rate is None else rate
        if not bps.is_integer() or bps <= 0:
            name = "The host rate" if rate is None else "rate"
            raise ValueError(f"{name} must be a positive whole number of bits/s.")
        if rto < 0 or (rto and to_ns(rto) == 0):
            raise ValueError("rto must be zero or at least one nanosecond.")
        if type(window) is not int or window < 0:
            raise ValueError("window must be a nonnegative integer byte count.")
        if variable_window and (cc is None or not window):
            raise ValueError("variable_window needs DCQCN and a positive window.")
        if host.pfc is not None and (host.pfc.priority is None) != (priority is None):
            raise ValueError("Pass priority= exactly when host.pfc.priority is set.")

        self.env, self.flow, self.host = env, flow, host
        self.size, self.mtu, self.rate = flow.size, mtu, int(bps)
        self.congestion_control = cc
        self.rto_ns = to_ns(rto)
        self.window, self.variable_window = window, variable_window
        if sink is not None:
            if not isinstance(sink, RoCESink):
                raise ValueError("Go-back-N needs a RoCESink at the other end.")
            if sink.size != flow.size:
                raise ValueError("Both ends must agree on the flow size.")
            if rto and not sink.duplicate_ack:
                raise ValueError("A nonzero rto requires duplicate_ack.")
            if not rto and window:
                self._check_window(sink.ack_every_packets)

        self.priority = flow.fid if priority is None else priority
        self.action = env.event()
        self.on_frame: Callable[[Packet], None] | None = None
        self.snd_una = 0        # First unacknowledged byte.
        self.next_psn = 0       # Next byte to send, possibly a retry.
        self.bytes_emitted = 0  # First byte never sent.
        self.retransmissions = self.timeouts = 0
        self.timer: Timer | None = None
        self.waiting = False
        start = max(to_ns(env.now), to_ns(flow.start_time or 0))
        self._last_frame_ns = start
        self.place = host.tx.register(self)
        host.senders[flow.fid] = self
        if sink is not None:
            sink.host.receivers[flow.fid] = sink
        host.next_packet_id()  # Days reserves one ID for the pacing timer token.
        self._tick_event: ScheduledEvent | None = call_at(
            env, start, self._tick, start, TIMER, host.origin.draw()
        )

    @property
    def frame_bytes(self) -> int:
        """The card can check credit before asking for a frame."""
        return min(self.mtu, self.size - self.next_psn)

    def _window_at(self, rate: int) -> int:
        if not self.variable_window:
            return self.window
        assert self.congestion_control is not None
        return max(1, self.window * rate // self.congestion_control.max_rate)

    def _check_window(self, cadence: int) -> None:
        """Without a timeout, each group must fit even after a rate cut."""
        # Only the first byte of the frame earning the ACK has to fit.
        packets = (self.size + self.mtu - 1) // self.mtu
        if self._window_at(self.rate) <= (min(packets, cadence) - 1) * self.mtu:
            raise ValueError("The window must reach an ACK when rto is zero.")
        if self.variable_window and packets > cadence:
            assert self.congestion_control is not None
            remaining = min(packets - cadence, cadence)
            floor = self.congestion_control.rate_floor
            if self._window_at(floor) <= (remaining - 1) * self.mtu:
                raise ValueError("The window must reach an ACK at the rate floor.")

    def _decide(
        self, now: int, *, end_ns: int | None = None, feedback: Packet | None = None,
    ) -> None:
        """Apply DCQCN on demand, then wait at the card or keep one tick."""
        cc = self.congestion_control
        if cc is not None:
            # Replies precede tied timers. Ticks, timeouts and service follow them.
            if feedback is None:
                cc.materialize(now + 1)
            elif self.snd_una == self.size:
                cc.advance(now, inclusive=False)
            elif feedback.ece:
                cc.on_feedback(now)
            else:
                cc.materialize(now)
            self.rate = cc.rate

        window = self._window_at(self.rate)
        if self.next_psn == self.size or (
            window and self.next_psn - self.snd_una >= window
        ):
            waiting = False
        elif self._tick_event is not None or (self.waiting and end_ns is None):
            return
        else:
            turn = self._last_frame_ns
            if self.bytes_emitted:
                # Pace in whole MTUs, converting bytes to bits at the current rate.
                turn += serialization_ns(self.mtu, self.rate)
            waiting = turn <= (now if end_ns is None else end_ns)
            if not waiting:
                self._tick_event = call_at(
                    self.env, turn, self._tick, turn, TIMER, self.host.origin.draw()
                )

        # At line rate the sender can keep its place across consecutive frames.
        if waiting != self.waiting:
            self.waiting = waiting
            self.host.tx.set_waiting(self)

    def _tick(self, now: int) -> None:
        """Recheck the rate when the tick fires, after same-time arrivals."""
        self._tick_event = None
        if self.snd_una == self.size:
            return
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
        if psn < self.bytes_emitted:
            self.retransmissions += 1
            self._retry_sent(psn, size)
        else:
            self.next_psn = self.bytes_emitted = psn + size
        self._last_frame_ns = to_ns(self.env.now)
        self._decide(self._last_frame_ns, end_ns=end_ns)
        if first_outstanding:
            self._restart()
        if self.on_frame is not None:
            self.on_frame(packet)
        return packet

    def _retry_sent(self, psn: int, size: int) -> None:
        """Go-back-N replays the entire suffix in order."""
        self.next_psn = psn + size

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
        if packet.kind in ("roce_selective_ack", "roce_selective_nack"):
            raise ValueError("Go-back-N cannot use selective RoCE feedback.")
        ack = packet.ack
        if ack is None or ack > self.bytes_emitted:
            raise ValueError("RoCE feedback must acknowledge sent bytes.")
        if self.snd_una == self.size:
            return
        nack = packet.kind == "roce_nack"
        current = ack > self.snd_una or (nack and ack == self.snd_una)
        if current:
            self.snd_una = ack
            # An older copy may carry the ACK past a rewound cursor.
            self.next_psn = ack if nack else max(ack, self.next_psn)
        # Even a stale reply can echo congestion. It cannot restart the RTO.
        self._decide(to_ns(self.env.now), feedback=packet)
        if current:
            self._restart()
        self.host.tx.reconsider()
        if ack == self.size:
            self.action.succeed()
