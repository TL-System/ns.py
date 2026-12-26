"""A paced TCP sender with BBR control and sender-owned segment accounting."""

import math
from collections.abc import Hashable
from dataclasses import dataclass
from typing import Any

import simpy

from ns.flow.flow import AppType, Flow
from ns.packet.packet import Packet
from ns.packet.rate_sample import Connection, RateSample
from ns.packet.tcp_generator import _Sender
from ns.utils.schedule import seconds, serialization_ns, to_ns
from ns.utils.timer import Timer


@dataclass
class SegmentState:
    """One unacknowledged byte range; packet attempts never own this state.

    Transport timestamps belong here. Delivery-rate metadata records the flight
    at the latest attempt and is copied into attempts for BBR's separate sampler.
    A partial ACK shortens this range without changing its original send time.
    """

    seq: int
    size: int
    first_tx_time: float
    last_tx_time: float
    first_sent_time: float = 0.0
    delivered_time: float | None = 0.0
    delivered: float = 0
    lost: int = 0
    is_app_limited: bool = False
    tx_in_flight: int = 0
    retransmit_count: int = 0
    self_lost: bool = False
    partial_acked: bool = False


class BBRPacketGenerator(_Sender):
    """Send application bytes with a congestion window and BBR pacing.

    Sizes, sequences and windows count bytes; BBR's pacing rate is bytes/second.
    ``finish_time`` is an exclusive deadline for new data. Already emitted bytes
    remain reliable after that deadline; ``None`` imposes no deadline.
    """

    def __init__(
        self, env: simpy.Environment, flow: Flow, cc: Any,
        element_id: Hashable | None = None, rtt_estimate: float = 0.14,
        granularity: float = 0.001, debug: bool = True,
    ) -> None:
        self.granularity = granularity
        cc.rs = RateSample()
        cc.C = Connection()
        self.mss = self._byte_count(getattr(cc, "mss", 512))
        if flow.size is not None:
            self._byte_count(flow.size, allow_zero=True)
        if not math.isfinite(rtt_estimate) or rtt_estimate <= 0:
            raise ValueError("rtt_estimate must be finite and positive")
        if not math.isfinite(granularity) or granularity <= 0:
            raise ValueError("granularity must be finite and positive")
        super().__init__(env, flow, cc, element_id, debug)
        self.max_ack = 0
        self._departure_ns = to_ns(cc.next_departure_time)
        self.rtt_estimate = rtt_estimate
        self.est_deviation = 0
        self._rtt_initialized = False
        # Align the initial timer, learned timer floor and backoff cap with Days:
        # one to sixty seconds, with a default clock granularity of one ms.
        self.rto = min(60, max(1, rtt_estimate * 2))
        self.sent_packets: dict[int, Packet] = {}
        self.segment_state: dict[int, SegmentState] = {}
        self.send_buffer = (
            int(flow.size or 0) if flow.typ == AppType.BULK_TRANSFER else 0
        )
        cc.C.write_seq = self.send_buffer

    @property
    def packet_in_flight(self) -> int:
        """Count each sent but unacknowledged byte once, even on a retry."""
        return self.next_seq - self.last_ack

    @property
    def timer(self) -> Timer | None:
        return self._timer if self.packet_in_flight else None

    @property
    def to_pkt_id(self) -> int:
        return self.last_ack if self.packet_in_flight else 0

    @staticmethod
    def _byte_count(
        value: float, allow_zero: bool = False, round_down: bool = False
    ) -> int:
        """TCP byte positions are integral, unlike generic queue packet sizes."""
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or (not round_down and int(value) != value)
                or value < (0 if allow_zero else 1)):
            raise ValueError("TCP byte counts must be integral and positive")
        return int(value)

    def _build_packet(self, state: SegmentState) -> Packet:
        """Create an attempt, preserving the original latency timestamp."""
        packet = Packet(
            state.first_tx_time, state.size, state.seq, src=self.flow.src,
            dst=self.flow.dst, flow_id=self.flow.fid,
            tx_in_flight=state.tx_in_flight,
        )
        packet.sent_time = state.last_tx_time
        packet.first_sent_time = state.first_sent_time
        packet.delivered_time = state.delivered_time
        packet.delivered = state.delivered
        packet.lost = state.lost
        packet.is_app_limited = state.is_app_limited
        packet.self_lost = state.self_lost
        return packet

    def _send_new_packet(self, packet_size: int) -> Packet:
        """Register every byte and the timer before synchronous forwarding."""
        packet_size = self._byte_count(packet_size)
        state = SegmentState(
            self.next_seq, packet_size, self.env.now, self.env.now,
            tx_in_flight=self.packet_in_flight + packet_size,
        )
        packet = self._build_packet(state)
        self._check_application_limited(
            self.next_seq + packet_size, self.packet_in_flight + packet_size,
        )
        self._record_sampling(state, packet, self.packet_in_flight)
        self.segment_state[state.seq] = state
        self.sent_packets[state.seq] = packet
        # A zero-delay downstream receiver may call put(ACK) inside out.put().
        # All sender accounting must already describe this emitted segment.
        self.next_seq += packet_size
        # BBR paces in bytes/s. Convert to bits/s for the link-time helper.
        self._departure_ns = to_ns(self.env.now)
        rate = self.congestion_control.pacing_rate
        if rate > 0:
            self._departure_ns += serialization_ns(packet_size, 8 * rate)
        self.congestion_control.next_departure_time = seconds(self._departure_ns)
        if not self.timers:
            self._restart_timer()
        self._check_application_limited(self.next_seq, self.packet_in_flight)
        if self.debug:
            print(f"BBR sends {state.seq}+{state.size} at {self.env.now:.4f}")
        self.out.put(packet)
        return packet

    def _retransmit(self, seq: int) -> None:
        """Replace only the packet attempt; outstanding bytes do not increase."""
        state = self.segment_state[seq]
        self.congestion_control.C.lost += state.size
        state.retransmit_count += 1
        state.last_tx_time = self.env.now
        state.tx_in_flight = self.packet_in_flight
        packet = self._build_packet(state)
        self._record_sampling(state, packet, self.packet_in_flight)
        self.sent_packets[seq] = packet
        self.out.put(packet)

    def _record_sampling(
        self, state: SegmentState, packet: Packet, flight: int
    ) -> None:
        """Every attempt snapshots current delivery; latency keeps first_tx_time."""
        self.congestion_control.rs.send_packet(
            packet, self.congestion_control.C, flight, self.env.now,
        )
        state.first_sent_time = packet.first_sent_time
        state.delivered_time = packet.delivered_time
        state.delivered = packet.delivered
        state.lost = packet.lost
        state.is_app_limited = packet.is_app_limited

    def _check_application_limited(self, next_seq: int, flight: int) -> None:
        connection = self.congestion_control.C
        assert connection is not None  # Attached in the sender constructor.
        connection.is_cwnd_limited = flight >= math.floor(self.congestion_control.cwnd)
        # An unlimited bulk source always has more bytes, even though we stage
        # one MSS at a time. A finite tail or waiting app write can limit supply.
        if self.flow.typ != AppType.BULK_TRANSFER or self.flow.size is not None:
            connection.check_if_application_limited(next_seq, self.mss, flight)

    def _schedule_application_arrival(self) -> None:
        interval = (
            self.flow.arrival_dist() if self.flow.arrival_dist else self.granularity
        )
        if not math.isfinite(interval) or to_ns(interval) <= 0:
            raise ValueError("application intervals must be finite and positive")
        self._write_ns = self._last_arrival_ns + to_ns(interval)

    def update_next_seq(self) -> None:
        """Accept scheduled application writes once, never by redrawing on ACKs."""
        if self.flow.typ == AppType.BULK_TRANSFER:
            if self.flow.size is None and self.send_buffer <= self.next_seq:
                self.send_buffer += self.mss
        else:
            if self._write_ns is None:
                self._schedule_application_arrival()
            assert self._write_ns is not None
            now = to_ns(self.env.now)
            while (self._write_ns <= now
                   and (self._finish_ns is None or self._write_ns < self._finish_ns)
                   and (self.flow.size is None or self.send_buffer < self.flow.size)):
                # Continuous size distributions are quantized once per write;
                # segmentation afterward never creates fractional TCP bytes.
                size = self._byte_count(
                    self.flow.size_dist() if self.flow.size_dist else self.mss,
                    round_down=True,
                )
                if self.flow.size is not None:
                    size = min(size, int(self.flow.size) - self.send_buffer)
                self.send_buffer += size
                assert self._write_ns is not None
                self._last_arrival_ns = self._write_ns
                if self.flow.size is not None and self.send_buffer >= self.flow.size:
                    break
                self._schedule_application_arrival()
        self.congestion_control.C.write_seq = self.send_buffer
        self._check_application_limited(self.next_seq, self.packet_in_flight)

    def _fill_window(self, now: int) -> None:
        """Keep at most one wakeup for a future write or paced departure."""
        while not self._again and self.next_seq != self.flow.size:
            self.update_next_seq()
            if self.next_seq == self.send_buffer:
                assert self._write_ns is not None
                self._schedule(self._write_ns)
                return
            available = math.floor(self.congestion_control.cwnd) - self.packet_in_flight
            self.congestion_control.C.is_cwnd_limited = available <= 0
            if available <= 0:
                return
            if self._departure_ns > now:
                self._schedule(self._departure_ns)
                return
            amount = min(self.mss, available, self.send_buffer - self.next_seq)
            self._send_new_packet(amount)

    def timeout_callback(self, packet_id: int = 0) -> None:
        """Declare the oldest attempt lost, back off and rearm before sending."""
        if not self.sent_packets:
            return
        state = self.segment_state[self.last_ack]
        self.dupack = 0
        if self.recovery_high_sequence is not None:
            self.congestion_control.dupack_over()
        self.recovery_high_sequence = self.next_seq
        self.congestion_control.set_before_control(self.env.now, self.packet_in_flight)
        # The controller receives its own metadata object, never a queued attempt.
        self.congestion_control.timer_expired(self._build_packet(state))
        self.rto = min(60, self.rto * 2)
        # Rearm before forwarding: an immediate ACK can safely cancel it.
        self._restart_timer()
        self._send(retry=True, fill=False)

    def _update_rto(self, sample: float) -> None:
        """RFC 6298 deviation uses the previous SRTT and an absolute error."""
        if not self._rtt_initialized:
            self.rtt_estimate = sample
            self.est_deviation = sample / 2
            self._rtt_initialized = True
        else:
            self.est_deviation = (3 * self.est_deviation
                                  + abs(self.rtt_estimate - sample)) / 4
            self.rtt_estimate = (7 * self.rtt_estimate + sample) / 8
        self.rto = min(60, max(1, self.rtt_estimate
                              + max(4 * self.est_deviation, self.granularity)))

    def put(self, ack: Packet) -> None:
        """Consume valid cumulative ACK bytes; ignore stale or unrelated ACKs."""
        frontier = ack.ack
        if (ack.flow_id != self.flow.fid + 10000
                or isinstance(frontier, bool) or not isinstance(frontier, int)
                or frontier < self.last_ack or frontier > self.next_seq
                or not self.sent_packets):
            return
        rs = self.congestion_control.rs
        rs.begin_ack()
        rs.newly_acked = frontier - self.last_ack
        if frontier == self.last_ack:
            self.dupack += 1
            self.congestion_control.set_before_control(
                self.env.now, self.packet_in_flight,
            )
            if self.dupack == 3 and self.recovery_high_sequence is None:
                # Three duplicate ACKs identify one loss episode. Additional
                # duplicates do not retransmit the same missing range again.
                self.recovery_high_sequence = self.next_seq
                state = self.segment_state[self.last_ack]
                self.congestion_control.consecutive_dupacks_received(
                    self._build_packet(state),
                )
                self._restart_timer()
                self._send(retry=True)
                return
            elif self.dupack > 3:
                state = self.segment_state[self.last_ack]
                self.congestion_control.more_dupacks_received(self._build_packet(state))
            self._send()
            return

        oldest = self.segment_state[self.last_ack]
        sample = None
        # Without timestamps/SACK, sample exactly one complete unretransmitted
        # segment. Cumulative/partial ACKs and retransmissions are ambiguous.
        if (oldest.seq == self.last_ack and frontier == oldest.seq + oldest.size
                and oldest.retransmit_count == 0 and not oldest.partial_acked):
            sample = self.env.now - oldest.first_tx_time
            # A synchronous ACK has a valid zero RTT; the RTO floor still applies.
            self._update_rto(sample)
        packet_id = self.last_ack
        while packet_id < frontier:
            state = self.segment_state[packet_id]
            acknowledged = min(state.size, frontier - state.seq)
            # A local copy keeps sampling's consumed marker off emitted packets.
            packet = self._build_packet(state)
            packet.size = acknowledged
            rs.updaterate_sample(packet, self.congestion_control.C, self.env.now)
            del self.sent_packets[packet_id]
            del self.segment_state[packet_id]
            if acknowledged < state.size:
                state.seq += acknowledged
                state.size -= acknowledged
                # A suffix no longer represents one complete RTT observation.
                state.partial_acked = True
                self.segment_state[state.seq] = state
                self.sent_packets[state.seq] = self._build_packet(state)
            packet_id += acknowledged
        self.last_ack = self.max_ack = frontier
        self.dupack = 0
        # Always finalize the group: synchronous ACKs are valid delivery credit
        # but have no usable rate interval. Never reuse a previous ACK's rate.
        rs.rtt = sample if sample is not None else -1
        min_rtt = getattr(self.congestion_control, "min_rtt", -1)
        rs.update_sample_group(
            self.congestion_control.C, min_rtt if math.isfinite(min_rtt) else -1,
        )
        # BBR controls the actual remaining flight after this ACK. Classic TCP
        # instead passes pre-ACK flight for its loss-window controller contract.
        self.congestion_control.set_before_control(self.env.now, self.packet_in_flight)
        self.congestion_control.ack_received(
            sample if sample is not None else 0, self.env.now,
        )
        self._restart_timer()
        retry = False
        if self.recovery_high_sequence is not None:
            if frontier >= self.recovery_high_sequence:
                self.recovery_high_sequence = None
                self.congestion_control.dupack_over()
            else:
                retry = True
        self.congestion_control.C.is_cwnd_limited = False
        self._send(retry=retry)
