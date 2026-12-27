"""RoCE with one pacing tick and one retransmission timer per sender."""

from collections import deque
from collections.abc import Callable, Hashable
from math import isfinite

import simpy

from ns.flow.dcqcn import DCQCN
from ns.flow.flow import Flow
from ns.flow.hpcc import HPCC
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.roce_sink import RoCESink, SelectiveAck, SelectiveRoCESink
from ns.utils.schedule import TIMER, call_at, seconds, serialization_ns, to_ns
from ns.utils.timer import Timer


def _switch_count(host: Host, flow: Flow, cc: HPCC) -> int | None:
    """Count the switches on the path, each of which adds a stamp to a frame.

    None means that the path is unknown. That is fine while stamps add no bytes.
    """
    count = host.switch_hops.get(flow.fid)
    if count is None and flow.path is not None:
        count = len(flow.path) - 2  # Without the two hosts.

    if count is None and cc.int_bytes_per_hop:
        raise ValueError(
            "Use Network(..., telemetry=True) and call net.route first, "
            "or set flow.path to size HPCC frames."
        )
    if count is not None and count < 1:
        raise ValueError("HPCC needs at least one switch on its path.")
    return count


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

    A fresh HPCC instead sets both window and rate from switch telemetry.
    Reserve INT bytes before sending by calling net.route or setting flow.path.
    Unlike the simulator of Li et al. (SIGCOMM 2019), Days paces a full MTU
    plus INT. A tick stays put up to one base RTT ahead. A turn already
    waiting at the card survives a rate cut if the window stays open.
    An old NACK cannot rewind the sender. An ACK can advance a rewound
    cursor, and the completing ACK freezes the rate and window. Days also
    supports a fixed timeout and ACKs for duplicate frames.

    Pass the destination sink to check the pair and register both ends,
    or wire the receiver yourself. Yield ``action`` for the final ACK.
    """

    def __init__(
        self,
        env: simpy.Environment,
        flow: Flow,
        *,
        host: Host,
        mtu: int,
        rto: float,
        rate: float | None = None,
        window: int = 0,
        priority: Hashable | None = None,
        sink: RoCESink | None = None,
        cc: DCQCN | HPCC | None = None,
        variable_window: bool = False,
    ) -> None:
        if type(flow.size) is not int or flow.size <= 0:
            raise ValueError("RoCE needs a positive integer flow size in bytes.")
        if flow.start_time is not None and flow.start_time < 0:
            raise ValueError("start_time must be nonnegative.")
        if flow.finish_time is not None:
            raise ValueError("RoCE takes a byte size and has no finish_time.")
        if type(mtu) is not int or mtu <= 0:
            raise ValueError("mtu must be a positive integer byte count.")

        # The controller, also under the name of its kind, and the bytes that
        # HPCC's stamps add to each frame.
        self._hpcc = None
        self._dcqcn = None
        self._int_bytes = 0
        if isinstance(cc, HPCC):
            if rate is not None or window or variable_window:
                raise ValueError("HPCC sets its own rate and window.")
            self._hpcc = cc
            self._hops = _switch_count(host, flow, cc)
            self._int_bytes = (self._hops or 0) * cc.int_bytes_per_hop
            rate, window = cc.pacing_rate, cc.cwnd
        elif cc is not None:
            if rate is not None:
                raise ValueError("Set the initial rate on the DCQCN controller.")
            self._dcqcn = cc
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
        self._wire_mtu = mtu + self._int_bytes
        self.congestion_control = cc
        self.rto_ns = to_ns(rto)
        self.window, self.variable_window = window, variable_window
        if sink is not None:
            if isinstance(sink, SelectiveRoCESink):
                raise ValueError("Go-back-N cannot use a SelectiveRoCESink.")
            if sink.size != flow.size:
                raise ValueError("Both ends must agree on the flow size.")
            if rto and not sink.duplicate_ack:
                raise ValueError("A nonzero rto requires duplicate_ack.")
            if not rto and window:
                self._check_window(sink.ack_every_packets)

        self.priority = flow.fid if priority is None else priority
        self.action = env.event()
        self.on_frame: Callable[[Packet], None] | None = None
        self.snd_una = 0  # First unacknowledged byte.
        self.next_psn = 0  # Next byte to send, possibly a retry.
        self.bytes_emitted = 0  # First byte never sent.
        self.retransmissions = self.timeouts = 0
        self.timer: Timer | None = None
        self.waiting = False
        start = max(to_ns(env.now), to_ns(flow.start_time or 0))
        self._last_frame_ns = start
        self.place = host.tx.register(self)
        if self._hpcc is not None:
            self._hpcc.bind(mtu, self.size)
        host.senders[flow.fid] = self
        if sink is not None:
            sink.host.receivers[flow.fid] = sink
        host.next_packet_id()  # Days reserves one ID for the pacing timer token.
        self._pacer = call_at(env, start, self._tick, start, TIMER, host.origin.draw())

    @property
    def frame_bytes(self) -> int:
        """The card can check credit before asking for a frame."""
        remaining = self.size - self.next_psn
        if remaining >= self.mtu:
            return self._wire_mtu
        return remaining + self._int_bytes if remaining else 0

    def _window_at(self, rate: int) -> int:
        if not self.variable_window:
            return self.window
        assert self.congestion_control is not None
        return max(1, self.window * rate // self.congestion_control.max_rate)

    def _check_window(self, cadence: int) -> None:
        """Without a timeout, each group must fit even after a rate cut."""
        # Only the first byte of the frame earning the ACK has to fit.
        packets = (self.size + self.mtu - 1) // self.mtu
        window = self._hpcc.min_window if self._hpcc else self._window_at(self.rate)
        if window <= (min(packets, cadence) - 1) * self.mtu:
            raise ValueError("The window must reach an ACK when rto is zero.")
        if self.variable_window and packets > cadence:
            assert self._dcqcn is not None
            remaining = min(packets - cadence, cadence)
            floor = self._dcqcn.rate_floor
            if self._window_at(floor) <= (remaining - 1) * self.mtu:
                raise ValueError("The window must reach an ACK at the rate floor.")

    def _decide(
        self,
        now: int,
        *,
        end_ns: int | None = None,
        feedback: Packet | None = None,
    ) -> None:
        """Apply DCQCN on demand, then wait at the card or keep one tick."""
        cc = self._dcqcn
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
        if self.next_psn == self.size or (window and self.next_psn - self.snd_una >= window):
            waiting = False
        elif self._pacer is not None or (
            self.waiting and (end_ns is None or self.rate >= self.host.rate)
        ):
            # At line rate the next turn is due by the end of this full frame.
            return
        else:
            turn = self._last_frame_ns
            if self.bytes_emitted:
                # Pace in whole MTUs, converting bytes to bits at the current rate.
                turn += serialization_ns(self._wire_mtu, self.rate)
            waiting = turn <= (now if end_ns is None else end_ns)
            if not waiting:
                if self._hpcc is not None:
                    turn = min(turn, now + self._hpcc.base_rtt_ns)
                key = self.host.origin.draw()
                self._pacer = call_at(self.env, turn, self._tick, turn, TIMER, key)

        if waiting != self.waiting:
            self.waiting = waiting
            self.host.tx.set_waiting(self)

    def _tick(self, now: int) -> None:
        """Recheck the rate when the tick fires, after same-time arrivals."""
        self._pacer = None
        if self.snd_una == self.size:
            return
        self._decide(now)
        self.host.tx.reconsider()

    def next_frame(self, end_ns: int) -> Packet:
        """Build one frame now. The card is busy until end_ns."""
        psn, size = self.next_psn, self.frame_bytes
        packet = Packet(
            self.env.now,
            size,
            psn,
            src=self.flow.src,
            dst=self.flow.dst,
            flow_id=self.flow.fid,
        )
        if self._hpcc is not None:
            packet.kind = "hpcc_data"
            packet.int_bytes = self._int_bytes
            size -= self._int_bytes  # PSNs and windows count only payload bytes.
        else:
            packet.kind = "roce_data"
        packet.uid = self.host.next_packet_id()
        packet.sent_time = self.env.now
        packet.ect = True
        first_outstanding = self.snd_una == self.bytes_emitted
        if psn < self.bytes_emitted:
            self.retransmissions += 1
            self.next_psn = self._next_psn(size)
        else:
            self.next_psn = self.bytes_emitted = psn + size
        self._last_frame_ns = to_ns(self.env.now)
        self._decide(self._last_frame_ns, end_ns=end_ns)
        if first_outstanding:
            self._restart()
        if self.on_frame is not None:
            self.on_frame(packet)
        return packet

    def _next_psn(self, retry_bytes: int) -> int:
        """Go-back-N replays the entire suffix in order."""
        return self.next_psn + retry_bytes

    def _restart(self) -> None:
        """Time the oldest outstanding byte, even while a replay waits."""
        if not self.rto_ns:
            return
        if self.snd_una == self.bytes_emitted:
            # Nothing is in flight. The next frame can reuse the queued wakeup,
            # but after the last ACK it would only prolong the run.
            if self.timer is not None and self.snd_una == self.size:
                self.timer.cancel()
            elif self.timer is not None:
                self.timer.stop()
        elif self.timer is None:
            self.timer = Timer(
                self.env,
                self.flow.fid,
                self._timeout,
                seconds(self.rto_ns),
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
        if packet.kind == "roce_selective_ack":
            raise ValueError("Go-back-N cannot use selective RoCE feedback.")
        ack = packet.ack
        if ack is None or ack > self.bytes_emitted:
            raise ValueError("RoCE feedback must acknowledge sent bytes.")
        if self.snd_una == self.size:
            return
        cc = self._hpcc
        if cc is not None:
            stamps = len(packet.hops)
            if not stamps or (self._hops is not None and stamps != self._hops):
                raise ValueError(
                    f"HPCC got {stamps} telemetry stamps for {self._hops or 'unknown'} switches. "
                    "Each switch output needs telemetry=True on exactly one stage."
                )
        nack = packet.kind in ("roce_nack", "hpcc_nack")
        current = ack > self.snd_una or (nack and ack == self.snd_una)
        if current:
            self.snd_una = ack
            # An older copy may carry the ACK past a rewound cursor.
            self.next_psn = ack if nack else max(ack, self.next_psn)
        # Even a stale reply can echo congestion. It cannot restart the RTO.
        if cc is not None:
            cc.on_ack(ack, self.next_psn, packet.hops, nack=nack)
            self.rate, self.window = cc.pacing_rate, cc.cwnd
            if ack == self.size and self._pacer is not None:
                self._pacer.cancel()
                self._pacer = None
        self._decide(to_ns(self.env.now), feedback=packet)
        if current:
            self._restart()
        self.host.tx.reconsider()
        if ack == self.size:
            self.action.succeed()


class SelectiveRoCE(RoCEPacketGenerator):
    """Pace new frames and repairs on the same card as Go-back-N.

    Like Days' executor/src/roce_selective.rs, adapt Ultra Ethernet 1.0.2
    §§3.5.11–12 to RoCE with one fixed timeout per flow and no packet trimming.

    Take the MTU and reorder window from the sink. Set a positive ``rto`` in
    seconds for the oldest missing frame. Yield ``action`` for True on the
    final ACK or False when ``retry_limit`` retries fail to close the gap.
    """

    def __init__(
        self,
        env: simpy.Environment,
        flow: Flow,
        *,
        host: Host,
        sink: SelectiveRoCESink,
        rto: float,
        retry_limit: int = 3,
        rate: float | None = None,
        window: int = 0,
        priority: Hashable | None = None,
        cc: DCQCN | None = None,
        variable_window: bool = False,
    ) -> None:
        if not isinstance(sink, SelectiveRoCESink):
            raise ValueError("Selective RoCE needs a SelectiveRoCESink.")
        if isinstance(cc, HPCC):
            raise ValueError("HPCC requires Go-back-N recovery.")
        if sink.size != flow.size:
            raise ValueError("Both ends must agree on the flow size.")
        if host is sink.host or host.env is not env or sink.host.env is not env:
            raise ValueError("Use two different hosts in the same environment.")
        if not isfinite(rto) or rto <= 0:
            raise ValueError("Selective RoCE needs a positive rto in seconds.")
        if type(retry_limit) is not int or retry_limit <= 0:
            raise ValueError("retry_limit must be a positive integer.")
        for endpoint in (host, sink.host):
            if flow.fid in endpoint.senders or flow.fid in endpoint.receivers:
                raise ValueError(
                    f"Host already has a flow with flow ID {flow.fid}. "
                    "Do not register the sink yourself: sink= does it."
                )
        if sink._bound:
            raise ValueError("Use a fresh selective sink for each flow.")
        super().__init__(
            env,
            flow,
            host=host,
            mtu=sink.mtu,
            rto=rto,
            rate=rate,
            window=window,
            priority=priority,
            cc=cc,
            variable_window=variable_window,
        )
        sink.host.receivers[flow.fid] = sink
        sink._bound = True
        self.reorder_packets = sink.reorder_packets
        self.retry_limit, self.retry_count = retry_limit, 0
        self.exhausted = False
        self._acked: set[int] = set()  # Received beyond the first gap.
        self._repairs: deque[int] = deque()  # In increasing PSN order.

    def _window_at(self, rate: int) -> int:
        """Repairs bypass both windows. New frames must fit both."""
        if self._repairs:
            return 0
        limit = self.reorder_packets * self.mtu
        return min(limit, super()._window_at(rate) or limit)

    def _next_psn(self, retry_bytes: int = 0) -> int:
        """Remove the sent repair and skip any acknowledged while waiting."""
        if retry_bytes:
            self._repairs.popleft()
        while self._repairs:
            psn = self._repairs[0]
            if psn >= self.snd_una and psn not in self._acked:
                return psn
            self._repairs.popleft()
        return self.bytes_emitted

    def _acknowledge(self, reply: SelectiveAck, ack: int) -> bool:
        """Even old reports add evidence. A missing bit never withdraws it."""
        trigger = reply.packet_id
        if not 0 <= trigger < self.bytes_emitted or trigger % self.mtu:
            raise ValueError("Selective ACK must name a sent frame.")
        old = self.snd_una
        for psn in (trigger, *reply.sack):
            if old <= psn < self.bytes_emitted:
                self._acked.add(psn)
        while self.snd_una < ack or self.snd_una in self._acked:
            self._acked.discard(self.snd_una)
            self.snd_una = min(self.size, self.snd_una + self.mtu)
        if self.snd_una > old:
            self.retry_count = 0
        return self.snd_una > old

    def _settle(self, restart: bool, feedback: Packet | None = None) -> None:
        now = to_ns(self.env.now)
        self.next_psn = self._next_psn()
        if self.exhausted or self.snd_una == self.size:
            cc = self._dcqcn
            if cc is not None:
                cc.advance(now, inclusive=feedback is None)
                self.rate = cc.rate
            if self.waiting:
                self.waiting = False
                self.host.tx.set_waiting(self)
            if self._pacer is not None:
                self._pacer.cancel()
                self._pacer = None
            self.action.succeed(not self.exhausted)
        else:
            self._decide(now, feedback=feedback)
        if self.exhausted or self.snd_una == self.bytes_emitted:
            assert self.timer is not None
            self.timer.cancel()
        elif restart:
            self._restart()
        self.host.tx.reconsider()

    def _timeout(self, _: int) -> None:
        """Queue every remaining hole, or give up after retry_limit tries."""
        self.timeouts += 1
        if self.retry_count == self.retry_limit:
            self.exhausted = True
            self._repairs.clear()
        else:
            self.retry_count += 1
            sent = range(self.snd_una, self.bytes_emitted, self.mtu)
            self._repairs = deque(psn for psn in sent if psn not in self._acked)
        self._settle(restart=True)

    def put(self, packet: Packet) -> None:
        """Restart the timeout only for cumulative progress."""
        if self.action.triggered:
            return
        ack = packet.ack
        if (
            ack is None
            or not 0 <= ack <= self.bytes_emitted
            or (ack != self.size and ack % self.mtu)
        ):
            raise ValueError("Selective feedback must refer to sent whole frames.")
        if not isinstance(packet, SelectiveAck):
            raise ValueError("Expected a selective RoCE ACK.")
        self._settle(self._acknowledge(packet, ack), packet)
