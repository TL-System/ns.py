"""A byte-sequenced TCP sender with cumulative ACKs and loss recovery.

Congestion control chooses a byte window; this transport owns segmentation,
logical outstanding data, RTT sampling, and one retransmission timer. It models
neither TCP timestamps nor SACK, so ambiguous ACKs cannot supply RTT samples.
"""

import math
from abc import ABC, abstractmethod
from collections.abc import Hashable
from dataclasses import dataclass
from typing import Any

import simpy

from ns.flow.cubic import TCPCubic
from ns.flow.flow import Flow
from ns.packet.packet import Packet
from ns.utils.schedule import ScheduledEvent, call_at, seconds, to_ns
from ns.utils.timer import Timer


@dataclass
class SegmentState:
    """An unacknowledged byte range, independent of any physical send attempt."""

    seq: int
    size: int
    first_tx_time: float
    last_tx_time: float
    retransmit_count: int = 0
    # A partial ACK makes timing ambiguous even if the suffix was never resent.
    rtt_eligible: bool = True


class _Sender(ABC):
    """The ACK-driven send loop and oldest-byte timer shared by TCP and BBR."""

    def __init__(
        self, env: simpy.Environment, flow: Flow, cc: Any,
        element_id: Hashable | None, debug: bool,
    ) -> None:
        self.env = env
        self.flow = flow
        self.congestion_control = cc
        self.element_id = element_id
        self.debug = debug
        self.out: Any = None
        self.next_seq = 0       # SND.NXT: next new byte to transmit
        self.send_buffer = 0    # application byte frontier (sent or waiting)
        self.last_ack = 0       # SND.UNA: oldest unacknowledged byte
        self.dupack = 0
        self.recovery_high_sequence: int | None = None
        self.rto = 1.0
        self._timer: Timer | None = None
        # Compatibility view: at most one entry, keyed by the oldest byte range.
        self.timers: dict[int, Timer] = {}
        self._action = env.event()
        self._deadline: ScheduledEvent | None = None
        self._finish_ns = None if flow.finish_time is None else to_ns(flow.finish_time)
        self._last_arrival_ns = max(to_ns(env.now), to_ns(flow.start_time or 0))
        self._write_ns: int | None = None
        self._sending = self._again = False
        self._retry: int | None = None
        self._schedule(self._last_arrival_ns)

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
        self._waiting = True
        if self._finish_ns is None or when < self._finish_ns:
            call_at(self.env, when, self._wake, None)

    def _wake(self, _: None) -> None:
        self._waiting = False
        self._send()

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
                if not self._again and self._fill and not self._waiting:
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
        # An ACK may have emptied and immediately refilled the window. Keep
        # the same timer process across that transition.
        if self.last_ack == self.next_seq and self._timer is not None:
            self._timer.stop()

    def _restart_timer(self) -> None:
        """Arm one deadline from now for the oldest outstanding byte range."""
        self.timers.clear()
        if self.last_ack == self.next_seq:
            return

        oldest = self.last_ack
        if self._timer is None:
            self._timer = Timer(self.env, oldest, self.timeout_callback, self.rto)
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
    """

    def __init__(
        self, env: simpy.Environment, flow: Flow, cc: Any,
        element_id: Hashable | None = None, debug: bool = False,
    ) -> None:
        self.mss = getattr(cc, "mss", 512)
        if isinstance(self.mss, bool) or not isinstance(self.mss, int) or self.mss <= 0:
            raise ValueError("TCP MSS must be a positive integer byte count.")
        if flow.size is not None and (
            isinstance(flow.size, bool) or not isinstance(flow.size, int)
            or flow.size < 0
        ):
            raise ValueError("TCP flow size must be a nonnegative integer byte count.")

        super().__init__(env, flow, cc, element_id, debug)
        self._cubic = isinstance(cc, TCPCubic)
        self.in_fast_recovery = False
        self.rtt_var = 0.0
        self.smoothed_rtt = 0.0
        self.last_rtt_sample = 0.0
        # Zero-delay compositions can measure RTT=0; zero is not a sentinel.
        self._rtt_initialized = False

        self.segment_state: dict[int, SegmentState] = {}
        # Retain the latest physical attempt for inspection; logical state above
        # is authoritative and is never reconstructed from mutable packets.
        self.sent_packets: dict[int, Packet] = {}

    @property
    def timer(self) -> Timer | None:
        return self._timer

    @property
    def bytes_in_flight(self) -> int:
        """Unique sent bytes not yet covered by the cumulative ACK."""
        return self.next_seq - self.last_ack

    def _build_packet(self, state: SegmentState) -> Packet:
        """Emit fresh attempt metadata, retaining the original latency clock."""
        return Packet(
            state.first_tx_time,
            state.size,
            state.seq,
            src=self.flow.src,
            dst=self.flow.dst,
            flow_id=self.flow.fid,
        )

    def _send_new_packet(self, packet_size: int) -> Packet:
        """Register the whole send transition before synchronous downstream put."""
        state = SegmentState(self.next_seq, packet_size, self.env.now, self.env.now)
        packet = self._build_packet(state)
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
        return packet

    def _retransmit(self, seq: int) -> None:
        """Record an attempt before forwarding, even if forwarding ACKs inline."""
        state = self.segment_state[seq]
        state.retransmit_count += 1
        state.last_tx_time = self.env.now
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
                size = self.mss if flow.size_dist is None else flow.size_dist()
                if not math.isfinite(size) or size < 1:
                    raise ValueError("TCP application bursts must contain a byte.")
                # Round each continuous application draw down once to whole bytes.
                self.send_buffer += int(size)
                if flow.size is not None:
                    self.send_buffer = min(self.send_buffer, int(flow.size))

            credit = math.floor(self.congestion_control.cwnd) - self.bytes_in_flight
            if credit < required:
                return
            amount = min(segment, self.send_buffer - self.next_seq, credit)
            self._send_new_packet(amount)

    def timeout_callback(self, packet_id: int = 0) -> None:
        """Retransmit only the oldest outstanding range and double the RTO."""
        if not self.segment_state or packet_id not in self.timers:
            return
        self._before_control()
        self.congestion_control.timer_expired()
        self.dupack = 0
        # Days records a recovery point even on timeout. Until that flight
        # drains each advancing ACK exposes the next missing byte range.
        self.recovery_high_sequence = self.next_seq
        self.in_fast_recovery = False
        # Backoff belongs to the connection, including its next new-data timer.
        # Match Days's 60-second maximum (permitted by RFC 6298 §2.5).
        self.rto = min(60.0, self.rto * 2)
        self._restart_timer()
        self._send(retry=True, fill=False)

    def _update_rtt(self, sample: float) -> None:
        """RFC 6298 estimator: update variance using the previous SRTT."""
        if not self._rtt_initialized:
            self.smoothed_rtt = sample
            self.rtt_var = sample / 2
            self._rtt_initialized = True
        else:
            self.rtt_var = 0.75 * self.rtt_var + 0.25 * abs(
                self.smoothed_rtt - sample
            )
            self.smoothed_rtt = 0.875 * self.smoothed_rtt + 0.125 * sample
        # Days uses a 1 ms estimator granularity. This lower bound on variation
        # does not quantize the simulator clock or floating-point RTT samples.
        self.rto = min(
            60.0, max(1.0, self.smoothed_rtt + max(0.001, 4 * self.rtt_var))
        )
        self.last_rtt_sample = sample

    def put(self, ack: Packet) -> None:
        """Accept only this flow's cumulative ACKs within transmitted bytes."""
        sequence = ack.ack
        if (
            ack.flow_id != self.flow.fid + 10000
            or not isinstance(sequence, int)
            or isinstance(sequence, bool)
            or sequence < self.last_ack
            or sequence > self.next_seq
            or not self.segment_state
        ):
            return

        if sequence == self.last_ack:
            self.dupack += 1
            if self.recovery_high_sequence is None and self.dupack == 3:
                # Recovery covers the bytes outstanding at entry. Later duplicate
                # ACKs may send fresh bytes but never move this exit frontier.
                self.recovery_high_sequence = self.next_seq
                self.in_fast_recovery = True
                self._before_control()
                self.congestion_control.consecutive_dupacks_received()
                self._restart_timer()
                self._send(retry=True, fill=False)
            elif self.in_fast_recovery:
                self._before_control()
                self.congestion_control.more_dupacks_received()
                self._send()
            return

        previous_ack = self.last_ack
        first = self.segment_state[previous_ack]
        # Without timestamps, only an ACK for exactly one complete, never-resent
        # segment has an unambiguous sample. Do not trust echoed packet.time.
        sample = None
        if (
            sequence == previous_ack + first.size
            and first.retransmit_count == 0
            and first.rtt_eligible
        ):
            sample = self.env.now - first.first_tx_time
            self._update_rtt(sample)
        self._before_control()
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
        high = self.recovery_high_sequence
        retry = high is not None and sequence < high
        if self.in_fast_recovery:
            if retry:
                # A NewReno partial ACK signals another hole: stay in recovery
                # and retransmit it without repeating the fast-loss reduction.
                hook = getattr(self.congestion_control, "partial_ack_received", None)
                if hook is not None:
                    hook(sequence - previous_ack, self.env.now)
            else:
                self.in_fast_recovery = False
                self.congestion_control.dupack_over()
                # The exit ACK does not also grow the congestion window.
        else:
            rtt = self.smoothed_rtt if sample is None else sample
            # Built-in loss controllers need the exact frontier advance, even
            # for short or cumulative ACKs. The bridge carries only a fresh
            # Karn sample (None if ambiguous); old custom callbacks keep their
            # two-argument interface and historical estimator-value fallback.
            hook = getattr(self.congestion_control, "ack_received_bytes", None)
            if hook is None:
                self.congestion_control.ack_received(rtt, self.env.now)
            else:
                hook(sequence - previous_ack, sample, self.env.now)
        # Equality exits fast recovery. Only advancing beyond the old flight
        # permits another fast retransmit (Days, RFC 6582 recovery guard).
        if high is not None and sequence > high:
            self.recovery_high_sequence = None
        if self.debug:
            print(
                f"TCP {self.element_id} ACK={self.last_ack}, "
                f"cwnd={self.congestion_control.cwnd:.1f} at {self.env.now:.4f}."
            )
        self._send(retry=retry)
