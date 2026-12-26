"""A byte-sequenced TCP sender with cumulative ACKs and loss recovery.

Congestion control chooses a byte window. The transport owns segmentation,
logical outstanding data, RTT sampling and one retransmission timer. As in
Days, the sink echoes the send time of the particular attempt it received.
"""

import math
from abc import ABC, abstractmethod
from collections.abc import Hashable
from dataclasses import dataclass
from typing import Any

import simpy

from ns.flow.cubic import TCPCubic
from ns.flow.dctcp import DCTCP
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.utils.schedule import NS_PER_SECOND, ScheduledEvent, call_at, seconds, to_ns
from ns.utils.timer import Timer


@dataclass(slots=True)
class SegmentState:
    """An unacknowledged byte range, independent of any physical send attempt."""

    seq: int
    size: int
    first_tx_ns: int
    last_tx_ns: int
    retransmit_count: int = 0
    # A partial ACK makes timing ambiguous even if the suffix was never resent.
    rtt_eligible: bool = True

    @property
    def first_tx_time(self) -> float:
        return seconds(self.first_tx_ns)

    @property
    def last_tx_time(self) -> float:
        return seconds(self.last_tx_ns)


class _Sender(ABC):
    """The ACK-driven send loop and oldest-byte timer shared by TCP and BBR."""

    mss: int

    def __init__(
        self, env: simpy.Environment, flow: Flow, cc: Any,
        element_id: Hashable | None, debug: bool, host: Host | None,
    ) -> None:
        self.env = env
        self.flow = flow
        self.congestion_control = cc
        self.element_id = element_id
        self.debug = debug
        self.out: Any = None
        self.origin = host.origin if host is not None else None
        self._ack_id = flow.fid if host is not None else flow.fid + 10000
        self._first_uid: int | None = None
        if host is not None:
            host.senders[flow.fid] = self
            self.out = host.tx
            # Days reserves the first attempt in flow order, before any starts.
            if flow.size != 0:
                self._first_uid = host.next_packet_id()
        self.next_seq = 0       # SND.NXT: next new byte to transmit
        self.send_buffer = 0    # application byte frontier (sent or waiting)
        self.last_ack = 0       # SND.UNA: oldest unacknowledged byte
        self.dupack = 0
        self.recovery_high_sequence: int | None = None
        self.rto_ns = NS_PER_SECOND
        self._srtt_ns: int | None = None
        self._rtt_var_ns = 0
        self._granularity_ns = to_ns(0.001)
        self._timer: Timer | None = None
        # Compatibility view: at most one entry, keyed by the oldest byte range.
        self.timers: dict[int, Timer] = {}
        self._action = env.event()
        self._deadline: ScheduledEvent | None = None
        self._finish_ns = None if flow.finish_time is None else to_ns(flow.finish_time)
        self._last_arrival_ns = max(to_ns(env.now), to_ns(flow.start_time or 0))
        self._write_ns: int | None = None
        self._wake_ns: int | None = None
        self._sending = self._again = False
        self._retry: int | None = None
        self._schedule(self._last_arrival_ns)

    @property
    def rto(self) -> float:
        return seconds(self.rto_ns)

    @rto.setter
    def rto(self, value: float) -> None:
        self.rto_ns = to_ns(value)

    def _update_rtt(self, sample: int) -> None:
        """Days' RFC 6298 estimator floors each average in nanoseconds."""
        srtt = self._srtt_ns
        if srtt is None:
            self._srtt_ns = sample
            self._rtt_var_ns = sample // 2
        else:
            self._rtt_var_ns = (3 * self._rtt_var_ns + abs(srtt - sample)) // 4
            self._srtt_ns = (7 * srtt + sample) // 8
        margin = max(self._granularity_ns, 4 * self._rtt_var_ns)
        self.rto_ns = min(60 * NS_PER_SECOND, max(NS_PER_SECOND, self._srtt_ns + margin))

    @property
    def last_arrival(self) -> float:
        return seconds(self._last_arrival_ns)

    @property
    def action(self) -> simpy.Event:
        """Wait for the last new byte or the exclusive new-data deadline."""
        # A blocked sender needs no finish wakeup unless someone waits for it.
        if (self._finish_ns is not None and not self._action.triggered
                and self._deadline is None):
            if to_ns(self.env.now) >= self._finish_ns:
                self._action.succeed()
            else:
                self._deadline = call_at(
                    self.env, self._finish_ns, self._action.succeed, None
                )
        return self._action

    def _schedule(self, when: int) -> None:
        """Wait for start, a write or pacing. ACKs can still request retries."""
        if self._finish_ns is None or when < self._finish_ns:
            self._wake_ns = when
            key = self.origin.draw() if self.origin is not None else None
            call_at(self.env, when, self._wake, None, key=key)

    def _wake(self, _: None) -> None:
        self._wake_ns = None
        self._send()

    def _write_size(self) -> int:
        """Round down once per write, before byte or window arithmetic."""
        draw = self.flow.size_dist
        if draw is None:
            return self.mss
        size = draw()
        if isinstance(size, bool) or not math.isfinite(size) or size < 1:
            raise ValueError("TCP application bursts must contain a byte.")
        # Convert even integral draws so NumPy's fixed-width integers cannot
        # overflow in sequence numbers or the scaled CUBIC window.
        return int(size)

    def _send(self, *, retry: bool = False, fill: bool = True) -> None:
        """Finish each put before acting on any ACK it returned inline."""
        if retry:
            self._retry = self.last_ack
        self._fill = fill
        if self._sending:
            self._again = True
            return
        self._sending = True
        try:
            while True:
                self._again = False
                if self._retry is not None:
                    seq, self._retry = self._retry, None
                    if seq == self.last_ack:
                        self._retransmit(seq)
                if not self._again and self._fill and self._wake_ns is None:
                    now = to_ns(self.env.now)
                    if self._finish_ns is None or now < self._finish_ns:
                        self._fill_window(now)
                if not self._again:
                    break
        finally:
            self._sending = False
        if self.next_seq == self.flow.size and not self._action.triggered:
            if self._deadline is not None:
                self._deadline.cancel()
            self._action.succeed()
        # No flight means no entry in timers. If the next write or paced send
        # precedes expiry it can rearm the sleeping timer without an interrupt.
        if (self.last_ack == self.next_seq and self._timer is not None
                and (self._wake_ns is None
                     or seconds(self._wake_ns) >= self._timer.timer_expiry)):
            self._timer.stop()

    def _restart_timer(self) -> None:
        """Arm one deadline from now for the oldest outstanding byte range."""
        self.timers.clear()
        if self.last_ack == self.next_seq:
            return

        oldest = self.last_ack
        if self._timer is None:
            self._timer = Timer(
                self.env, oldest, self.timeout_callback, self.rto, origin=self.origin
            )
        else:
            self._timer.timer_id = oldest
            self._timer.restart(self.rto)
        self.timers[oldest] = self._timer

    @abstractmethod
    def _fill_window(self, now: int) -> None:
        """Send new data until the window, application or pacer blocks."""

    @abstractmethod
    def _retransmit(self, seq: int) -> None:
        """Send a fresh attempt for the first missing byte range."""

    @abstractmethod
    def timeout_callback(self, packet_id: int = 0) -> None:
        """Apply a timeout and request a retry."""


class TCPPacketGenerator(_Sender):
    """Generate TCP data from a Flow and a congestion-control byte window.

    ``start_time`` and ``finish_time`` are absolute simulation seconds. The
    finish boundary excludes new data, while already transmitted data continues
    to be acknowledged or retransmitted. An omitted finish time is unbounded.
    The maximum data segment size follows ``cc.mss`` (512 for older controllers
    without that attribute). Public sequence/window fields are measured in bytes.
    An optional host registers the sender by flow ID, supplies the transmit
    queue and orders timers. Pair it with a TCPSink on the destination host.
    """

    def __init__(
        self, env: simpy.Environment, flow: Flow, cc: Any,
        element_id: Hashable | None = None, debug: bool = False,
        *, host: Host | None = None,
    ) -> None:
        self.mss = getattr(cc, "mss", 512)
        if isinstance(self.mss, bool) or not isinstance(self.mss, int) or self.mss <= 0:
            raise ValueError("TCP MSS must be a positive integer byte count.")
        if flow.size is not None and (
            isinstance(flow.size, bool) or not isinstance(flow.size, int)
            or flow.size < 0
        ):
            raise ValueError("TCP flow size must be a nonnegative integer byte count.")

        super().__init__(env, flow, cc, element_id, debug, host)
        self._cubic = isinstance(cc, TCPCubic)
        self._dctcp = cc if isinstance(cc, DCTCP) else None
        self.in_fast_recovery = False
        self.last_rtt_sample = 0.0

        self.segment_state: dict[int, SegmentState] = {}
        # Retain the latest physical attempt for inspection; logical state above
        # is authoritative and is never reconstructed from mutable packets.
        self.sent_packets: dict[int, Packet] = {}

    @property
    def smoothed_rtt(self) -> float:
        return seconds(self._srtt_ns or 0)

    @property
    def rtt_var(self) -> float:
        return seconds(self._rtt_var_ns)

    @property
    def timer(self) -> Timer | None:
        return self._timer

    @property
    def bytes_in_flight(self) -> int:
        """Unique sent bytes not yet covered by the cumulative ACK."""
        return self.next_seq - self.last_ack

    def _build_packet(self, state: SegmentState) -> Packet:
        """Emit fresh attempt metadata, retaining the original latency clock."""
        packet = Packet(
            state.first_tx_time,
            state.size,
            state.seq,
            src=self.flow.src,
            dst=self.flow.dst,
            flow_id=self.flow.fid,
        )
        packet.ect = self._dctcp is not None
        packet.sent_time = state.last_tx_time
        return packet

    def _send_new_packet(self, packet_size: int, now: int) -> None:
        """Register the whole send transition before synchronous downstream put."""
        state = SegmentState(self.next_seq, packet_size, now, now)
        packet = self._build_packet(state)
        packet.uid, self._first_uid = self._first_uid, None
        self.segment_state[state.seq] = state
        self.sent_packets[state.seq] = packet
        self.next_seq += packet_size
        # Later new segments share the oldest segment's deadline (RFC 6298 §5).
        if not self.timers:
            self._restart_timer()
        if self.debug:
            print(
                f"TCP {self.element_id} sends seq={state.seq}, "
                f"bytes={state.size} at {self.env.now:.4f}."
            )
        self.out.put(packet)

    def _retransmit(self, seq: int) -> None:
        """Record an attempt before forwarding, even if forwarding ACKs inline."""
        state = self.segment_state[seq]
        state.retransmit_count += 1
        state.last_tx_ns = to_ns(self.env.now)
        packet = self._build_packet(state)
        self.sent_packets[state.seq] = packet
        if self.debug:
            print(
                f"TCP {self.element_id} retransmits seq={state.seq}, "
                f"bytes={state.size} at {self.env.now:.4f}."
            )
        self.out.put(packet)

    def _before_control(self) -> None:
        """Supply pre-feedback flight size to controllers that accept context."""
        hook = getattr(self.congestion_control, "set_before_control", None)
        if hook is not None:
            hook(self.env.now, self.bytes_in_flight)

    def _fill_window(self, now: int) -> None:
        """Use buffered bytes and due writes until the window or app blocks."""
        flow = self.flow
        while not self._again and self.next_seq != flow.size:
            segment = self.mss
            if flow.size is not None:
                segment = min(segment, int(flow.size) - self.next_seq)
            # Bulk data is one byte stream. A short Reno segment need not
            # split the next segment at an artificial application boundary.
            if flow.arrival_dist is None and flow.size_dist is None:
                self.send_buffer = self.next_seq + segment
            # CUBIC saves credit until a whole segment (or final tail) fits.
            required = segment if self._cubic else 1
            while self.send_buffer - self.next_seq < required:
                if flow.arrival_dist is not None:
                    if self._write_ns is None:
                        interval = flow.arrival_dist()
                        if not math.isfinite(interval) or interval < 0:
                            raise ValueError("TCP intervals must be nonnegative.")
                        self._write_ns = self._last_arrival_ns + to_ns(interval)
                    if self._write_ns > now:
                        self._schedule(self._write_ns)
                        return
                    self._last_arrival_ns, self._write_ns = self._write_ns, None
                self.send_buffer += self._write_size()
                if flow.size is not None:
                    self.send_buffer = min(self.send_buffer, int(flow.size))

            cc = self.congestion_control
            window = cc.cwnd_bytes if self._cubic else math.floor(cc.cwnd)
            credit = window - self.bytes_in_flight
            if credit < required:
                return
            amount = min(segment, self.send_buffer - self.next_seq, credit)
            self._send_new_packet(amount, now)
            # Days permits one fresh segment per extra duplicate or partial
            # ACK in fast recovery, after any retry of the missing segment.
            if self.in_fast_recovery:
                return

    def timeout_callback(self, packet_id: int = 0) -> None:
        """Retransmit only the oldest outstanding range and double the RTO."""
        if not self.segment_state or packet_id not in self.timers:
            return
        if self._dctcp is not None:
            self._dctcp.on_timeout(to_ns(self.env.now), self.next_seq)
            self._copy_recovery(self._dctcp)
        else:
            self._before_control()
            self.congestion_control.timer_expired()
            self.dupack = 0
            # Until this flight drains each advancing ACK exposes another hole.
            self.recovery_high_sequence = self.next_seq
            self.in_fast_recovery = False
        # Backoff belongs to the connection, including its next new-data timer.
        # Match Days's 60-second maximum (permitted by RFC 6298 §2.5).
        self.rto_ns = min(60 * NS_PER_SECOND, self.rto_ns * 2)
        self._restart_timer()
        self._send(retry=True, fill=False)

    def _copy_recovery(self, cc: DCTCP) -> None:
        """DCTCP owns recovery. Keep the sender's public counters in sync."""
        self.dupack = cc.duplicate_acks
        self.in_fast_recovery = cc.in_fast_recovery
        self.recovery_high_sequence = cc.recovery_high_sequence or None

    def _duplicate_ack(self) -> bool:
        """Return whether this duplicate ACK just triggered fast retransmit."""
        self.dupack += 1
        if self.recovery_high_sequence is None and self.dupack == 3:
            self.recovery_high_sequence = self.next_seq
            self.in_fast_recovery = True
            self._before_control()
            self.congestion_control.consecutive_dupacks_received()
            return True
        if self.in_fast_recovery:
            self._before_control()
            self.congestion_control.more_dupacks_received()
        return False

    def put(self, ack: Packet) -> None:
        """Accept only this flow's cumulative ACKs within transmitted bytes."""
        sequence = ack.ack
        if (
            ack.flow_id != self._ack_id
            or not isinstance(sequence, int)
            or isinstance(sequence, bool)
            or sequence < self.last_ack
            or sequence > self.next_seq
            or not self.segment_state
        ):
            return

        if self._dctcp is not None:
            retry = self._dctcp.on_ack(
                to_ns(self.env.now), sequence, self.next_seq, ack.ece
            )
            self._copy_recovery(self._dctcp)
        elif sequence == self.last_ack:
            retry = self._duplicate_ack()
        else:
            self._before_control()
            retry = False

        if sequence == self.last_ack:
            if retry:
                self._restart_timer()
                self._send(retry=True, fill=False)
            elif self.in_fast_recovery:
                self._send()
            return

        previous_ack = self.last_ack
        first = self.segment_state[previous_ack]
        # TCPSink echoes even a retry or a packet that closes several gaps.
        # For hand-built ACKs with no echo, retain Karn's unambiguous samples.
        sent = ack.sent_time
        if (sent is None and sequence == previous_ack + first.size
                and first.retransmit_count == 0 and first.rtt_eligible):
            sent = first.first_tx_time
        sample = None
        if sent is not None:
            elapsed = max(1, to_ns(self.env.now) - to_ns(sent))
            self._update_rtt(elapsed)
            self.last_rtt_sample = sample = seconds(elapsed)
        self.last_ack = sequence
        self.dupack = 0

        # Retire complete ranges; trim a partially ACKed range to its outstanding
        # suffix. Physical attempts already downstream remain untouched.
        seq = previous_ack
        while seq < sequence:
            state = self.segment_state.pop(seq)
            attempt = self.sent_packets.pop(seq)
            seq += state.size
            if seq > sequence:
                state.seq = sequence
                state.size = seq - sequence
                state.rtt_eligible = False
                self.segment_state[sequence] = state
                # The last physical attempt may also contain ACKed prefix bytes;
                # retain it for inspection without mutating downstream ownership.
                self.sent_packets[sequence] = attempt

        self._restart_timer()
        if self._dctcp is None:
            retry = self._advance_window(sequence - previous_ack, sample)
        if self.debug:
            print(
                f"TCP {self.element_id} ACK={self.last_ack}, "
                f"cwnd={self.congestion_control.cwnd:.1f} at {self.env.now:.4f}."
            )
        self._send(retry=retry)

    def _advance_window(self, advance: int, sample: float | None) -> bool:
        """Apply Reno-style ACK feedback and request a retry below the frontier."""
        high = self.recovery_high_sequence
        retry = high is not None and self.last_ack < high
        if self.in_fast_recovery:
            if self._cubic:
                # Update the attempt RTT during recovery without normal growth.
                self.congestion_control.ack_received_bytes(advance, sample, self.env.now)
            if retry:
                # A NewReno partial ACK signals another hole: stay in recovery
                # and retransmit it without repeating the fast-loss reduction.
                hook = getattr(self.congestion_control, "partial_ack_received", None)
                if hook is not None:
                    hook(advance, self.env.now)
            else:
                self.in_fast_recovery = False
                if self._cubic:
                    self.congestion_control.dupack_over(self.env.now)
                else:
                    self.congestion_control.dupack_over()
        else:
            rtt = self.smoothed_rtt if sample is None else sample
            # Old controllers accept two arguments and expect the current
            # estimate when a caller supplies a timestamp-free ambiguous ACK.
            hook = getattr(self.congestion_control, "ack_received_bytes", None)
            if hook is None:
                self.congestion_control.ack_received(rtt, self.env.now)
            else:
                hook(advance, sample, self.env.now)
        # Equality exits fast recovery. Only advancing beyond the old flight
        # permits another fast retransmit (Days, RFC 6582 recovery guard).
        if high is not None and self.last_ack > high:
            self.recovery_high_sequence = None
        return retry
