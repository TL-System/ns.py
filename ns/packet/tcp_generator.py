"""A byte-sequenced TCP sender with cumulative ACKs and loss recovery.

TCP delivers a stream of bytes reliably over a network that may drop packets.
Every byte has a sequence number: its position in the stream, starting at zero.
The sender cuts the stream into segments (one per packet). The receiver answers
each with an acknowledgment (ACK) that names the first byte it is still missing.
Such an ACK is "cumulative": it covers every byte before that number.

Bytes that are sent but not yet acknowledged are "in flight". The sender keeps
their number within the congestion window. A segment that gets lost is found in
one of two ways: several ACKs name the same missing byte, or no progress is made
for a whole retransmission timeout (RTO).

Congestion control chooses a byte window. The transport owns segmentation,
logical outstanding data, RTT sampling and one retransmission timer. As in
Days, a simulator written in Rust, the sink echoes the send time of the
particular attempt it received. An "attempt" is one transmission of a segment,
so a segment that is sent again has several.

The window algorithms live in `ns/flow/`, and `ns/packet/tcp_sink.py` is the
receiving end.
"""

import math
from collections.abc import Hashable
from dataclasses import dataclass
from typing import Any

import simpy

from ns.flow.cubic import TCPCubic
from ns.flow.dctcp import DCTCP
from ns.flow.flow import ACK_ID_OFFSET, Flow
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.utils.schedule import NS_PER_SECOND, ScheduledEvent, call_at, seconds, to_ns
from ns.utils.timer import Timer

# The smallest safety margin of the retransmission timeout: 1 ms, in nanoseconds.
# This is the "G" of RFC 6298, the standard that defines the timeout.
RTO_GRANULARITY_NS = 1_000_000


@dataclass(slots=True)
class SegmentState:
    """An unacknowledged byte range, independent of any physical send attempt.

    The sender keeps one for each segment that is in flight. A retransmission
    builds a new packet from it, so packets already in the network never change.
    """

    # Sequence number of the first byte, and the number of bytes.
    seq: int
    size: int

    # When the range was first sent, and last sent, in nanoseconds.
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


class TCPPacketGenerator:
    """Generate TCP data from a Flow and a congestion-control byte window.

    ``start_time`` and ``finish_time`` are absolute simulation seconds. The
    finish boundary excludes new data, while already transmitted data continues
    to be acknowledged or retransmitted. An omitted finish time is unbounded.
    The maximum data segment size follows ``cc.mss`` (512 for older controllers
    without that attribute). Public sequence/window fields are measured in bytes.
    An optional host registers the sender by flow ID, supplies the transmit
    queue and orders timers. Pair it with a TCPSink on the destination host.

    Three things make the sender act, and each ends in `_send`:

    - the start, or a later write by the application (`_wake`, scheduled by the
      sender itself);
    - an arriving ACK (`put`, called by whatever delivers packets to the sender);
    - an expired retransmission timer (`timeout_callback`, called by the Timer).

    The sender tells the congestion control `cc` what happens, and reads the
    window back from it. These are the calls:

    - `ack_received_bytes(bytes, rtt, now)` for an ACK of new bytes outside fast
      recovery, or `ack_received(rtt, now)` if `cc` lacks the former (CUBIC also
      gets `ack_received_bytes` during fast recovery);
    - `consecutive_dupacks_received()` on the third duplicate ACK, and
      `more_dupacks_received()` on each one after it;
    - `dupack_over()` when fast recovery ends;
    - `timer_expired()` on a timeout;
    - optionally, if `cc` has them, `set_before_control(now, bytes_in_flight)`
      before feedback, `retransmission_lost(in_fast_recovery)` before a timeout
      while an earlier loss is being repaired, and `partial_ack_received(bytes,
      now)`.

    A DCTCP controller is different. It takes over the handling of ACKs and
    timeouts through `on_ack` and `on_timeout`, including the recovery state.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    flow: Flow
        what to send. `flow.size` is in bytes (None: no limit). Without
        `arrival_dist` and `size_dist` the data is all ready at the start.
        Otherwise the application writes it over time: `arrival_dist` returns
        seconds between writes (none: the next write is as soon as the last is
        sent), and `size_dist` returns bytes per write (none: one MSS).
    cc: congestion control
        an object from `ns/flow/`, such as TCPReno, TCPCubic or DCTCP. It
        holds the window in bytes.
    element_id: int, str or None
        a name used only in debug output. Defaults to None.
    debug: bool
        whether to print sends and ACKs. Defaults to False.
    host: Host or None
        the machine the sender runs on. Defaults to None: connect `out`
        yourself.
    """

    def __init__(
        self,
        env: simpy.Environment,
        flow: Flow,
        cc: Any,
        element_id: Hashable | None = None,
        debug: bool = False,
        *,
        host: Host | None = None,
    ) -> None:
        self.mss = getattr(cc, "mss", 512)
        if isinstance(self.mss, bool) or not isinstance(self.mss, int) or self.mss <= 0:
            raise ValueError("TCP MSS must be a positive integer byte count.")
        if flow.size is not None and (
            isinstance(flow.size, bool) or not isinstance(flow.size, int) or flow.size < 0
        ):
            raise ValueError("TCP flow size must be a nonnegative integer byte count.")

        self.env = env
        self.flow = flow
        self.congestion_control = cc
        self.element_id = element_id
        self.debug = debug

        # Where data packets go next.
        self.out: Any = None

        # Orders this sender's events among others at the same nanosecond.
        self.origin = host.origin if host is not None else None

        # The flow ID that ACKs for this connection carry. Without a host the
        # sink adds 10000, so that switches can route ACKs apart from data.
        self._ack_id = flow.fid if host is not None else flow.fid + ACK_ID_OFFSET

        # A transmission ID reserved for the first packet, used only with a host.
        self._first_uid: int | None = None

        if host is not None:
            # The host hands arriving ACKs to `put`, and takes data into its
            # transmit queue.
            host.senders[flow.fid] = self
            self.out = host.tx

            # Days reserves the first attempt in flow order, before any starts.
            if flow.size != 0:
                self._first_uid = host.next_packet_id()

        # The sliding window, in sequence numbers (bytes). RFC names are given
        # in capitals. Bytes from last_ack up to next_seq are in flight.
        self.next_seq = 0  # SND.NXT: next new byte to transmit
        self.send_buffer = 0  # application byte frontier (sent or waiting)
        self.last_ack = 0  # SND.UNA: oldest unacknowledged byte

        # Loss detection. `dupack` counts ACKs that repeat `last_ack`. After a
        # loss, `recovery_high_sequence` is where `next_seq` stood at that time:
        # ACKs below it point at further holes. None outside such a period.
        self.dupack = 0
        self.recovery_high_sequence: int | None = None

        # The retransmission timeout in nanoseconds, 1 s before any sample.
        self.rto_ns = NS_PER_SECOND

        # The smoothed round-trip time and its variation, in nanoseconds.
        self._srtt_ns = 0  # zero until the first sample, which is at least 1 ns
        self._rtt_var_ns = 0

        # The one retransmission timer, created at the first send.
        self.timer: Timer | None = None

        # Compatibility view: at most one entry, keyed by the oldest byte range.
        self.timers: dict[int, Timer] = {}

        # The completion event behind `action`, and the event that triggers it at
        # the finish time.
        self._action = env.event()
        self._deadline: ScheduledEvent | None = None

        # Times in nanoseconds: the finish time (None: never), and the latest
        # application write, which the next interval is counted from.
        self._finish_ns = None if flow.finish_time is None else to_ns(flow.finish_time)
        self._last_arrival_ns = max(to_ns(env.now), to_ns(flow.start_time or 0))

        # A write that has been drawn but is not yet due, and the time of the
        # scheduled wakeup, if there is one.
        self._write_ns: int | None = None
        self._wake_ns: int | None = None

        # State of the send loop (see `_send`): whether it is running, whether it
        # was asked to run again, and the byte it was asked to retransmit.
        self._sending = self._again = False
        self._retry: int | None = None

        # CUBIC counts its window in its own way, and DCTCP handles ACKs itself.
        self._cubic = isinstance(cc, TCPCubic)
        self._dctcp = cc if isinstance(cc, DCTCP) else None

        # Fast recovery is the period after three duplicate ACKs.
        self.in_fast_recovery = False

        # The latest round-trip time sample, in seconds.
        self.last_rtt_sample = 0.0

        # Both are keyed by the first byte of a segment still in flight.
        self.segment_state: dict[int, SegmentState] = {}

        # Retain the latest physical attempt for inspection; logical state above
        # is authoritative and is never reconstructed from mutable packets.
        self.sent_packets: dict[int, Packet] = {}

        # Wake up at the start time.
        self._schedule(self._last_arrival_ns)

    @property
    def rto(self) -> float:
        """The retransmission timeout in seconds."""
        return seconds(self.rto_ns)

    @rto.setter
    def rto(self, value: float) -> None:
        self.rto_ns = to_ns(value)

    def _update_rtt(self, sample: int) -> None:
        """Days' RFC 6298 estimator floors each average in nanoseconds.

        `sample` is one round-trip time (RTT) in nanoseconds. The result is a
        new timeout: the smoothed RTT plus a margin for its variation.
        """
        srtt = self._srtt_ns
        if srtt == 0:
            # The first sample is all that is known.
            self._srtt_ns = sample
            self._rtt_var_ns = sample // 2
        else:
            # Running averages. The variation gives the new sample a weight of
            # 1/4 and is updated first, against the old average. The average
            # gives it 1/8.
            self._rtt_var_ns = (3 * self._rtt_var_ns + abs(srtt - sample)) // 4
            self._srtt_ns = (7 * srtt + sample) // 8

        # Keep the timeout between 1 and 60 seconds. This also replaces any
        # doubling left over from earlier timeouts.
        margin = max(RTO_GRANULARITY_NS, 4 * self._rtt_var_ns)
        self.rto_ns = min(60 * NS_PER_SECOND, max(NS_PER_SECOND, self._srtt_ns + margin))

    @property
    def last_arrival(self) -> float:
        """When the application last wrote, in seconds."""
        return seconds(self._last_arrival_ns)

    @property
    def action(self) -> simpy.Event:
        """Wait for the last new byte or the exclusive new-data deadline.

        Yield this event in a SimPy process. It does not wait for the last ACK.
        """

        # A blocked sender needs no finish wakeup unless someone waits for it.
        if self._finish_ns is not None and not self._action.triggered and self._deadline is None:
            if to_ns(self.env.now) >= self._finish_ns:
                self._action.succeed()
            else:
                self._deadline = call_at(self.env, self._finish_ns, self._action.succeed, None)
        return self._action

    def _schedule(self, when: int) -> None:
        """Wait for the start or a write. ACKs can still request retries."""

        # Nothing new may be sent at or after the finish time, so skip the event.
        if self._finish_ns is None or when < self._finish_ns:
            self._wake_ns = when
            key = self.origin.draw() if self.origin is not None else None
            call_at(self.env, when, self._wake, when, key=key)

    def start_now(self) -> None:
        """Fill an opening window due now, within the event that released this flow.

        A collective calls this after connecting the sender. Waiting for the
        ordinary wakeup could let another arrival take the next packet ID.
        """
        self._wake(to_ns(self.env.now))

    def _wake(self, when: int) -> None:
        """Handle the start, or an application write that has come due."""
        # The scheduled start has nothing left to do after start_now().
        if self._wake_ns != when:
            return
        self._wake_ns = None
        self._send()

    def _write_size(self) -> int:
        """Return the bytes of the next application write.

        Round down once per write, before byte or window arithmetic.
        """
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
        """Finish each put before acting on any ACK it returned inline.

        This is the one place that transmits: a requested retransmission first,
        then as much new data as the window allows.

        With no delay on the path, `out.put` can lead to the receiver and back,
        so that `put` calls this method again before the first call returns.
        Such a nested call only leaves a note, and the outer loop acts on it.

        `retry` asks to resend the oldest unacknowledged segment. `fill` says
        whether new data may follow; the latest call decides.
        """

        # Remember which byte to resend: an ACK may cover it before its turn.
        if retry:
            self._retry = self.last_ack
        self._fill = fill

        # Nested call: the running loop takes over.
        if self._sending:
            self._again = True
            return

        self._sending = True
        try:
            while True:
                self._again = False

                # First the retransmission, if that byte is still missing.
                if self._retry is not None:
                    seq, self._retry = self._retry, None
                    if seq == self.last_ack:
                        self._retransmit(seq)

                # Then new data, unless an ACK has just arrived (start over), or
                # the sender is waiting for a later write or past its finish.
                if not self._again and self._fill and self._wake_ns is None:
                    now = to_ns(self.env.now)
                    if self._finish_ns is None or now < self._finish_ns:
                        self._fill_window(now)

                if not self._again:
                    break
        finally:
            self._sending = False

        # The last byte of the flow has been sent: trigger `action`.
        if self.next_seq == self.flow.size and not self._action.triggered:
            if self._deadline is not None:
                self._deadline.cancel()
            self._action.succeed()

        # With nothing in flight there is nothing to time out. No flight means no
        # entry in timers, so an expiry would be ignored. If the next write
        # precedes expiry it can rearm the sleeping timer without an interrupt.
        if self.last_ack == self.next_seq and self.timer is not None:
            if self._wake_ns is None:
                # No write is to come either. Remove the queued wakeup, which
                # would only prolong the run.
                self.timer.cancel()
            elif seconds(self._wake_ns) >= self.timer.timer_expiry:
                self.timer.stop()

    def _restart_timer(self) -> None:
        """Arm one deadline from now for the oldest outstanding byte range."""
        self.timers.clear()

        # Nothing in flight, nothing to time.
        if self.last_ack == self.next_seq:
            return

        # Create the timer once, and rearm the same one afterwards.
        oldest = self.last_ack
        if self.timer is None:
            self.timer = Timer(
                self.env, oldest, self.timeout_callback, self.rto, origin=self.origin
            )
        else:
            self.timer.timer_id = oldest
            self.timer.restart(self.rto)
        self.timers[oldest] = self.timer

    @property
    def smoothed_rtt(self) -> float:
        """The running average of the round-trip time, in seconds."""
        return seconds(self._srtt_ns)

    @property
    def rtt_var(self) -> float:
        """How much the round-trip time varies, in seconds."""
        return seconds(self._rtt_var_ns)

    @property
    def bytes_in_flight(self) -> int:
        """Unique sent bytes not yet covered by the cumulative ACK."""
        return self.next_seq - self.last_ack

    def _build_packet(self, state: SegmentState) -> Packet:
        """Emit fresh attempt metadata, retaining the original latency clock.

        `packet.time` is when the bytes were first sent, so that the delay a
        sink measures includes recovery. `packet.sent_time` is this attempt's
        send time, which the sink echoes for the round-trip time.
        """

        # The packet ID is the sequence number of the first byte.
        packet = Packet(
            state.first_tx_time,
            state.size,
            state.seq,
            src=self.flow.src,
            dst=self.flow.dst,
            flow_id=self.flow.fid,
        )

        # Only DCTCP asks the network to mark packets rather than just drop them.
        packet.ect = self._dctcp is not None
        packet.sent_time = state.last_tx_time
        return packet

    def _send_new_packet(self, packet_size: int, now: int) -> None:
        """Register the whole send transition before synchronous downstream put.

        The ACK may return inside `out.put`, so all books must be current first.
        """
        state = SegmentState(self.next_seq, packet_size, now, now)
        packet = self._build_packet(state)

        # Use the reserved ID once. It is None afterwards, and the host then
        # numbers the packet itself.
        packet.uid, self._first_uid = self._first_uid, None

        # The segment is now in flight.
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
        """Record an attempt before forwarding, even if forwarding ACKs inline.

        `seq` is the first byte of the segment to send again. The bytes in
        flight do not change, and neither does the timer here.
        """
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
        """Use buffered bytes and due writes until the window or app blocks.

        `now` is in nanoseconds. Each turn of the loop sends one segment.
        """
        flow = self.flow

        # Stop at the end of the flow, or when an ACK returned and `_send` must
        # start over.
        while not self._again and self.next_seq != flow.size:
            # The largest segment: one MSS, or what is left of the flow.
            segment = self.mss
            if flow.size is not None:
                segment = min(segment, int(flow.size) - self.next_seq)

            # Bulk data is one byte stream. A short Reno segment need not
            # split the next segment at an artificial application boundary.
            if flow.arrival_dist is None and flow.size_dist is None:
                self.send_buffer = self.next_seq + segment

            # All written bytes are sent: the application has to write more.
            if self.send_buffer == self.next_seq:
                if flow.arrival_dist is not None:
                    # Writes follow each other at the drawn intervals, whether
                    # or not the sender kept up. An overdue one is taken at once.
                    if self._write_ns is None:
                        interval = flow.arrival_dist()
                        if not math.isfinite(interval) or interval < 0:
                            raise ValueError("TCP intervals must be nonnegative.")
                        self._write_ns = self._last_arrival_ns + to_ns(interval)

                    # Not yet due: sleep until it is.
                    if self._write_ns > now:
                        self._schedule(self._write_ns)
                        return

                    self._last_arrival_ns, self._write_ns = self._write_ns, None

                # Add the write to the buffer, without passing the flow size.
                self.send_buffer += self._write_size()
                if flow.size is not None:
                    self.send_buffer = min(self.send_buffer, int(flow.size))

            # A segment may go if the window has room: `credit` is the window
            # less the bytes in flight. Whole bytes only.
            cc = self.congestion_control
            window = cc.cwnd_bytes if self._cubic else math.floor(cc.cwnd)
            credit = window - self.bytes_in_flight
            amount = min(segment, self.send_buffer - self.next_seq)

            # As in Days, CUBIC saves credit until all of this segment fits.
            # Other controllers send a shorter segment if at least one byte fits.
            if credit < (amount if self._cubic else 1):
                return

            self._send_new_packet(min(amount, credit), now)

            # Days permits one fresh segment per extra duplicate or partial
            # ACK in fast recovery, after any retry of the missing segment.
            if self.in_fast_recovery:
                return

    def timeout_callback(self, packet_id: int = 0) -> None:
        """Retransmit only the oldest outstanding range and double the RTO.

        The timer calls this when no ACK of new bytes (nor a fast retransmit)
        has rearmed it for a whole timeout. `packet_id` is the first byte of the
        range that the timer was armed for.
        """

        # An expiry that was armed for bytes no longer outstanding.
        if packet_id not in self.timers:
            return

        # Tell the congestion control, which shrinks its window.
        if self._dctcp is not None:
            self._dctcp.on_timeout(to_ns(self.env.now), self.next_seq)
            self._copy_recovery(self._dctcp)
        else:
            self._before_control()
            if self.in_fast_recovery or self.last_ack < (self.recovery_high_sequence or 0):
                # An earlier loss is not yet repaired, so a retransmission was lost too.
                hook = getattr(self.congestion_control, "retransmission_lost", None)
                if hook is not None:
                    hook(self.in_fast_recovery)
            self.congestion_control.timer_expired()
            self.dupack = 0

            # Until this flight drains each advancing ACK exposes another hole.
            self.recovery_high_sequence = self.next_seq
            self.in_fast_recovery = False

        # Backoff belongs to the connection, including its next new-data timer.
        # Match Days's 60-second maximum (permitted by RFC 6298 §2.5).
        self.rto_ns = min(60 * NS_PER_SECOND, self.rto_ns * 2)

        # Time the retransmission, and send it without any new data.
        self._restart_timer()
        self._send(retry=True, fill=False)

    def _copy_recovery(self, cc: DCTCP) -> None:
        """DCTCP owns recovery. Keep the sender's public counters in sync."""
        self.dupack = cc.duplicate_acks
        self.in_fast_recovery = cc.in_fast_recovery
        self.recovery_high_sequence = cc.recovery_high_sequence or None

    def _duplicate_ack(self) -> bool:
        """Return whether this duplicate ACK just triggered fast retransmit.

        A duplicate ACK means that a later segment arrived while the one at
        `last_ack` has not. A packet may only be late, so the sender waits for
        the third one before it sends the segment again ("fast retransmit").
        This starts "fast recovery". Each further duplicate tells the congestion
        control that one more segment has left the network.

        Not used with DCTCP, which counts duplicates itself.
        """
        self.dupack += 1

        # The third one, unless an earlier loss is still being repaired.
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
        """Accept only this flow's cumulative ACKs within transmitted bytes.

        The network calls this for each arriving ACK. `ack.ack` is the first
        byte the receiver is missing.
        """
        sequence = ack.ack

        # Ignore other flows, ACKs that are old or claim unsent bytes, and
        # anything that arrives when nothing is outstanding.
        if (
            ack.flow_id != self._ack_id
            or not isinstance(sequence, int)
            or isinstance(sequence, bool)
            or sequence < self.last_ack
            or sequence > self.next_seq
            or not self.segment_state
        ):
            return

        # Let the right party react. `retry` asks for a retransmission.
        if self._dctcp is not None:
            retry = self._dctcp.on_ack(to_ns(self.env.now), sequence, self.next_seq, ack.ece)
            self._copy_recovery(self._dctcp)
        elif sequence == self.last_ack:
            retry = self._duplicate_ack()
        else:
            self._before_control()
            retry = False

        # A duplicate ACK frees no bytes, so it ends here.
        if sequence == self.last_ack:
            if retry:
                # Fast retransmit: only the missing segment goes out.
                self._restart_timer()
                self._send(retry=True, fill=False)
            elif self.in_fast_recovery:
                # The window may have grown enough for one new segment.
                self._send()
            return

        # From here on, the ACK covers new bytes.
        previous_ack = self.last_ack
        first = self.segment_state[previous_ack]

        # Take a round-trip time sample. TCPSink echoes the send time of the
        # attempt that caused the ACK, so even a retry or a packet that closes
        # several gaps gives a clear sample. For hand-built ACKs with no echo,
        # retain Karn's unambiguous samples: exactly one segment, sent only once,
        # so that it is certain which transmission the ACK answers.
        sent = ack.sent_time
        if (
            sent is None
            and sequence == previous_ack + first.size
            and first.retransmit_count == 0
            and first.rtt_eligible
        ):
            sent = first.first_tx_time

        sample = None
        if sent is not None:
            elapsed = max(1, to_ns(self.env.now) - to_ns(sent))
            self._update_rtt(elapsed)
            self.last_rtt_sample = sample = seconds(elapsed)

        # Slide the window, and start counting duplicates afresh.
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

        # Progress: give the now oldest segment a full timeout from here.
        self._restart_timer()

        # Let the window react (DCTCP has already done so).
        if self._dctcp is None:
            retry = self._advance_window(sequence - previous_ack, sample)

        if self.debug:
            print(
                f"TCP {self.element_id} ACK={self.last_ack}, "
                f"cwnd={self.congestion_control.cwnd:.1f} at {self.env.now:.4f}."
            )

        self._send(retry=retry)

    def _advance_window(self, advance: int, sample: float | None) -> bool:
        """Apply Reno-style ACK feedback and request a retry below the frontier.

        `advance` is the number of newly acknowledged bytes, and `sample` the
        round-trip time in seconds, or None if there is none. The frontier is
        `recovery_high_sequence`. An ACK below it shows that the next segment is
        missing too, whether the loss was found by duplicate ACKs or a timeout.
        """
        high = self.recovery_high_sequence
        retry = high is not None and self.last_ack < high

        if self.in_fast_recovery:
            if self._cubic:
                # Update the attempt RTT during recovery without normal growth.
                self.congestion_control.ack_received_bytes(advance, sample, self.env.now)

            if retry:
                # A "partial ACK" (NewReno, a refinement of TCP Reno) signals
                # another hole: stay in recovery and retransmit it without
                # repeating the fast-loss reduction.
                hook = getattr(self.congestion_control, "partial_ack_received", None)
                if hook is not None:
                    hook(advance, self.env.now)
            else:
                # Everything sent before the loss has arrived: leave recovery.
                self.in_fast_recovery = False
                if self._cubic:
                    self.congestion_control.dupack_over(self.env.now)
                else:
                    self.congestion_control.dupack_over()
        else:
            # Normal growth, also while recovering from a timeout.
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
