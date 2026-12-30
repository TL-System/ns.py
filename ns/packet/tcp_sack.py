"""A TCP sender and receiver that use selective acknowledgments (SACK).

`SackSink` reports in each ACK which data has arrived beyond the first missing byte, and `SackTCP`
sends again only what is missing. Use them together, in place of `TCPPacketGenerator` and `TCPSink`.
What to report and what to send is decided in `ns/flow/sack.py`. This module turns the decisions
into packets, measures round-trip times and runs the timer.

With `BBR` as its congestion control, `SackTCP` follows `ns/flow/bbr.py` instead, which also says at
what time each packet may leave.
"""

from bisect import bisect_right
from collections import deque
from collections.abc import Hashable
from typing import Any

import simpy

from ns.flow.bbr import BBR, BBRSender
from ns.flow.flow import Flow
from ns.flow.sack import SackReceiver, SackSender, Segment, option_bytes
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.packet.tcp_generator import SegmentState, TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.utils.schedule import TIMER, call_at, seconds, to_ns
from ns.utils.timer import Timer


class SackSink(TCPSink):
    """Receive one TCP connection and report which data arrived beyond a gap.

    Each arriving segment is answered at once, with the first missing byte in `ack` and up to four
    blocks in `sack_blocks` (RFC 2018). The blocks make the ACK longer than 40 bytes: by 12 bytes
    for the first and 8 for each further one.

    The parameters are those of `TCPSink`.
    """

    def __init__(self, *args: Any, **options: Any) -> None:
        super().__init__(*args, **options)
        self.received = SackReceiver()

    def put(self, packet: Packet) -> simpy.Event:
        """Accept the data and send an ACK, even for a duplicate segment."""
        # Record the arrival as every sink does, then the bytes.
        PacketSink.put(self, packet)
        start = packet.packet_id
        self.received.receive(start, start + int(packet.size))
        self.next_seq_expected = self.received.frontier

        assert self.out is not None
        assert isinstance(packet.flow_id, int)  # TCP flow IDs are numeric.

        blocks = self.received.blocks
        acknowledgment = Packet(
            packet.time,
            size=40 + option_bytes(len(blocks)),
            packet_id=start,
            flow_id=packet.flow_id + self._ack_offset,
        )
        acknowledgment.ack = self.next_seq_expected
        acknowledgment.sack_blocks = tuple(blocks)

        # As in `TCPSink`: echo a mark to DCTCP only, the path number of a sprayed flow, and when
        # this attempt was sent.
        acknowledgment.ece = packet.ect and packet.ce
        acknowledgment.echo_spray(packet)
        acknowledgment.sent_time = packet.sent_time

        self.out.put(acknowledgment)
        return self._accepted


class SackTCP(TCPPacketGenerator):
    """Send a flow of known size with SACK (RFC 6675), and TCP Reno, CUBIC, DCTCP or BBR.

    The start, the numbering of packets, the round-trip times and the timeout are those of
    `TCPPacketGenerator`. What differs is which bytes go out, and when, after a loss.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    flow: Flow
        what to send. `flow.size` is in bytes and is needed. All data is ready at the start, so
        `arrival_dist`, `size_dist` and `finish_time` are not supported.
    cc: congestion control
        a `TCPReno`, `TCPCubic`, `DCTCP` or `BBR`. BBR takes reordered packets for lost, so it refuses a
        flow whose packets can take several paths.
    element_id: int, str or None
        a name used only in debug output. Defaults to None.
    debug: bool
        whether to print sends and ACKs. Defaults to False.
    host: Host or None
        the machine the sender runs on. Defaults to None: connect `out` yourself.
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
        # Refuse before the host gets to know this sender.
        if flow.size is None:
            raise ValueError("TCP with SACK needs a flow size.")
        if flow.arrival_dist or flow.size_dist or flow.finish_time is not None:
            raise ValueError("TCP with SACK sends all data of a flow from its start.")
        if isinstance(cc, BBR):
            if host is not None and flow.fid in host.reordered_flows | host.sprayed_flows:
                raise ValueError("BBR takes reordered packets for lost.")
            self.accepts_reordering = self.accepts_spraying = False
            self.rules: SackSender = BBRSender(int(flow.size), cc)
        else:
            self.rules = SackSender(int(flow.size), cc)
        super().__init__(env, flow, cc, element_id, debug, host=host)
        if isinstance(cc, BBR) and host is not None:
            host.next_packet_id()  # Days reserves one ID for the event that lets a packet depart.

        # When each segment of new data was first sent, by its first byte, for the delay that a
        # sink measures. Segments that are sent again may have other boundaries.
        self._first_bytes: list[int] = []
        self._first_times: list[int] = []

        # When pacing lets the next packet leave, if an event waits for it (only with BBR).
        self._departure_ns: int | None = None

        # ACKs that arrived while packets were being handed over.
        self._waiting: deque[Packet] = deque()

    def _send(self, *, retry: bool = False, fill: bool = True) -> None:
        """The flow starts."""
        self._act(self.rules.begin(to_ns(self.env.now)))
        self._answer()

    def put(self, ack: Packet) -> None:
        """Take an ACK of this flow. The network calls this for each one that arrives.

        Even an ACK that is older than the last may report data that no other ACK did.
        """
        sequence = ack.ack
        if (
            ack.flow_id == self._ack_id
            and isinstance(sequence, int)
            and not isinstance(sequence, bool)
        ):
            self._waiting.append(ack)
            self._answer()

    def _answer(self) -> None:
        """Handle the waiting ACKs, one after the other.

        With no delay on the path, handing over a packet can bring its ACK back at once. It then
        waits until all packets of that step are on their way.
        """
        while self._waiting and not self._sending:
            ack = self._waiting.popleft()
            assert ack.ack is not None and ack.sent_time is not None
            now = to_ns(self.env.now)

            # The echo of the send time gives one round trip. Only an ACK of new bytes counts.
            elapsed = max(1, now - to_ns(ack.sent_time))
            if min(ack.ack, self.rules.nxt) > self.rules.una:
                self._update_rtt(elapsed)
                self.last_rtt_sample = seconds(elapsed)
                self.rules.rto_ns = self.rto_ns

            self._act(self.rules.on_ack(ack.ack, list(ack.sack_blocks), now, elapsed, ack.ece))

    def timeout_callback(self, packet_id: int = 0) -> None:
        """No progress for a whole timeout: send the oldest segment again."""
        self._act(self.rules.on_timeout(to_ns(self.env.now)))
        self._answer()

    def _depart(self, now: int) -> None:
        """Pacing lets a packet leave, unless an ACK or a timeout has already sent it."""
        self._act(self.rules.on_tick(now))
        self._answer()

    def _plan_departure(self) -> None:
        """Wait for the next departure. Its time never moves back, so an event stays where it is."""
        due = self.rules.departure_ns
        if due is not None and due != self._departure_ns:
            self._departure_ns = due
            key = self.origin.draw() if self.origin is not None else None
            call_at(self.env, due, self._depart, due, TIMER, key)

    def _act(self, segments: list[Segment]) -> None:
        """Bring the timer and the public counters up to date, then send."""
        rules, control = self.rules, self.rules.control
        self.last_ack, self.next_seq = rules.una, rules.nxt
        self.send_buffer = rules.nxt
        self.dupack = control.duplicate_acks
        self.in_fast_recovery = control.in_recovery
        self.recovery_high_sequence = control.recovery_point or None
        self.rto_ns = rules.rto_ns

        # The timer comes first, because an ACK may arrive while a packet is handed over.
        if rules.timer_ns is None:
            if self.timer is not None:
                self.timer.cancel()
        elif self.timer is None:
            self.timer = Timer(
                self.env, rules.una, self.timeout_callback, self.rto, origin=self.origin
            )
        elif rules.timer_restarted:
            self.timer.timer_id = rules.una
            self.timer.restart(self.rto)

        self._plan_departure()

        # Forget the times of segments that are acknowledged as a whole.
        done = bisect_right(self._first_bytes, rules.una) - 1
        if done > 0:
            del self._first_bytes[:done], self._first_times[:done]

        self._sending = True
        for segment in segments:
            self._emit(segment)
        self._sending = False

        # The last byte of the flow has been sent: trigger `action`.
        if self.next_seq == self.flow.size and not self._action.triggered:
            self._action.succeed()

    def _emit(self, segment: Segment) -> None:
        """Build the packet of one segment and hand it over."""
        start, size, again = segment
        now = to_ns(self.env.now)
        if not again:
            self._first_bytes.append(start)
            self._first_times.append(now)
        first = self._first_times[bisect_right(self._first_bytes, start) - 1]
        packet = self._build_packet(SegmentState(start, size, first, now))

        # The host numbers all packets but the first, whose number was reserved.
        packet.uid, self._first_uid = self._first_uid, None

        if self.debug:
            verb = "resends" if again else "sends"
            print(f"TCP {self.element_id} {verb} seq={start}, bytes={size} at {self.env.now:.4f}.")
        self.out.put(packet)
