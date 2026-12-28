"""RoCE with one pacing tick and one retransmission timer per sender.

RoCE is RDMA (remote direct memory access) over Converged Ethernet: a network
card sends a stream of bytes to another one and repeats what gets lost. A
"frame" here is one data packet, with at most one MTU (maximum transmission
unit) of payload.

A sender numbers the bytes, not the packets. A PSN (packet sequence number) is
the offset of a frame's first byte in the flow. With Go-back-N, three offsets
describe how far a transfer has come:

    0 .......... snd_una .......... next_psn .......... bytes_emitted .......... size
      acknowledged   |  sent, waiting    |  sent, but to be    |  never sent
                     |  for an ACK       |  sent again         |

`next_psn` equals `bytes_emitted` until a loss makes the sender go back. In
`SelectiveRoCE`, `next_psn` is the next frame to repair, if there is one.

The sender does not queue frames. It "waits at the card" when it may send, and
the host's card (`ns/host/host.py`) calls `next_frame` when its turn comes.
Between frames it "paces": it spaces their starts in time so that they average
its rate. A "tick" is the single event that ends such a pause.

`RoCEPacketGenerator` recovers from a loss with Go-back-N: it goes back to the
first unacknowledged byte and sends everything from there again. `SelectiveRoCE`
repeats only the frames that the receiver has not reported.
"""

from bisect import bisect_left
from collections import deque
from collections.abc import Callable, Hashable
from math import isfinite

import simpy

from ns.flow.dcqcn import DCQCN
from ns.flow.flow import Flow
from ns.flow.hpcc import HPCC
from ns.flow.nscc import NSCC, Record
from ns.flow.swift import Swift
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.roce_sink import (
    RoCESink,
    SelectiveAck,
    SelectiveNack,
    SelectiveRoCESink,
    SwiftSink,
)
from ns.scheduler.trim import Trim
from ns.utils.schedule import TIMER, call_at, seconds, serialization_ns, to_ns
from ns.utils.timer import Timer


def switch_count(host: Host, flow: Flow) -> int | None:
    """Count the switches on the flow's path. None means that the path is unknown."""
    if flow.fid in host.switch_hops:
        return host.switch_hops[flow.fid]  # From `Network.route`.
    return None if flow.path is None else len(flow.path) - 2  # Without the two hosts.


def _stamp_count(host: Host, flow: Flow, cc: HPCC) -> int | None:
    """Count the stamps on an HPCC frame, one per switch.

    None means that the path is unknown. That is fine while stamps add no bytes.
    """
    count = switch_count(host, flow)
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
    Specification, Vol. 1 and Annex A17.

    **Sequence numbers.** As in Days' scalar/qp.rs, PSNs count bytes instead of
    packets. The offset of a frame also determines its size, so recovery needs
    just three offsets and no record of sent packets.

    **Loss.** A NACK (the receiver reports a gap) or the retransmission timeout
    sends the sender back to the first unacknowledged byte. Set rto to zero
    seconds for NACK-only recovery. An old NACK, for bytes that are since
    acknowledged, cannot rewind the sender. An ACK can advance a rewound
    cursor (`next_psn`), when an older copy of the data did arrive. Days also
    supports a fixed timeout and ACKs for duplicate frames.

    **Window.** The window limits the bytes that are sent but not acknowledged.
    A new frame may start while fewer than `window` bytes are in flight. A zero
    byte window is unlimited.

    **Rate.** The sender paces its frames at a rate. The fixed rate defaults to
    the card's bits/s. A congestion controller, passed as ``cc``, can change it:

    * DCQCN. Pass a fresh DCQCN as ``cc`` to pace from ECN echoes (congestion
      marks) on ACKs and NACKs. With ``variable_window``, the window scales
      with the controller's rate.
    * HPCC. A fresh HPCC instead sets both window and rate from switch
      telemetry, stamps that the switches write into each frame (INT). The
      stamps take room, so reserve INT bytes before sending by calling
      net.route or setting flow.path.

    The completing ACK freezes the rate and window.

    **Timing rules.** Unlike the simulator of Li et al. (SIGCOMM 2019), Days
    paces a full MTU plus INT, even before a short last frame. A tick that is
    set stays put when the rate changes, and with HPCC it is at most one base
    RTT (round-trip time) ahead. A turn already waiting at the card survives a
    rate cut if the window stays open.

    Pass the destination sink to check the pair and register both ends,
    or wire the receiver yourself. Yield ``action`` for the final ACK.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    flow: Flow
        `size` in bytes (a positive integer), `start_time` in seconds, and the
        `fid`, `src` and `dst` of the frames. No `finish_time`.
    host: Host
        the sending machine.
    mtu: int
        largest payload of a frame in bytes.
    rto: float
        retransmission timeout in seconds, or 0 for none.
    rate: float or None
        pacing rate in bits/s, a whole number. Defaults to None, the host's
        rate. Must stay None with `cc`, which brings its own rate.
    window: int
        most bytes in flight. Defaults to 0, no limit.
    priority: hashable or None
        the PFC priority of the data. Defaults to None, the flow ID. Give it
        exactly when the host's PFC has its own priority function.
    sink: RoCESink or None
        the receiver, registered for this flow if given. Defaults to None.
    cc: DCQCN, HPCC or None
        a congestion controller, one per flow. Defaults to None.
    variable_window: bool
        scale `window` with the DCQCN rate. Defaults to False.
    """

    # The kind of the data frames. SwiftRoCE replaces it. HPCC names its own.
    _data_kind = "roce_data"

    # The label of the frames from now on. SwiftRoCE sets it for a flow routed by label.
    flow_label: int | None = None

    # Whether packets may overtake each other without being taken for lost.
    accepts_reordering = False

    # Whether a switch may trim a frame that finds no room (`ns.scheduler.trim`).
    _trimmable = False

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
        # Check the flow and the frame size.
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

        # The controller decides where the initial rate and window come from.
        if isinstance(cc, HPCC):
            if rate is not None or window or variable_window:
                raise ValueError("HPCC sets its own rate and window.")
            self._hpcc = cc
            self._hops = _stamp_count(host, flow, cc)
            self._int_bytes = (self._hops or 0) * cc.int_bytes_per_hop

            # HPCC starts with a full window, and the rate that goes with it.
            rate, window = cc.pacing_rate, cc.cwnd
        elif isinstance(cc, Swift):
            # Swift needs delay samples and pacing that this class does not do.
            raise ValueError("Use SwiftRoCE with a SwiftSink for cc=Swift(...).")
        elif cc is not None:
            if rate is not None:
                raise ValueError("Set the initial rate on the DCQCN controller.")
            self._dcqcn = cc
            rate = cc.rate

        # Check the rate, timeout, window and priority.
        bps = host.rate if rate is None else rate
        if not bps.is_integer() or bps <= 0:
            name = "The host rate" if rate is None else "rate"
            raise ValueError(f"{name} must be a positive whole number of bits/s.")
        if not isfinite(rto) or rto < 0 or (rto and to_ns(rto) == 0):
            raise ValueError("rto must be zero or at least one nanosecond.")
        if type(window) is not int or window < 0:
            raise ValueError("window must be a nonnegative integer byte count.")
        if variable_window and (cc is None or not window):
            raise ValueError("variable_window needs DCQCN and a positive window.")
        if host.pfc is not None and (host.pfc.priority is None) != (priority is None):
            raise ValueError("Pass priority= exactly when host.pfc.priority is set.")

        if flow.fid in host.reordered_flows and not self.accepts_reordering:
            raise ValueError("Go-back-N takes reordered packets for lost. Use SelectiveRoCE.")

        self.env, self.flow, self.host = env, flow, host

        # Sizes in bytes and the current rate in bits/s. A full frame on the
        # wire is the MTU plus any telemetry.
        self.size, self.mtu, self.rate = flow.size, mtu, int(bps)
        self._wire_mtu = mtu + self._int_bytes

        # The controller, the timeout in ns and the window in bytes.
        self.congestion_control: DCQCN | HPCC | Swift | NSCC | None = cc
        self.rto_ns = to_ns(rto)
        self.window, self.variable_window = window, variable_window

        # A sink, if given, must fit this sender. With a timeout it has to
        # answer duplicates, or a lost final ACK would be retried forever.
        # Without one, the window must not close before the next ACK is due.
        if sink is not None:
            if isinstance(sink, SelectiveRoCESink):
                raise ValueError("Go-back-N cannot use a SelectiveRoCESink.")

            # A SwiftSink accepts only the frames of a SwiftRoCE sender, and a
            # FalconSink only those of a FalconRoCE sender.
            if isinstance(sink, SwiftSink) and self._data_kind != sink._data_kind:
                raise ValueError("Use SwiftRoCE with a SwiftSink, FalconRoCE with a FalconSink.")
            if sink.size != flow.size:
                raise ValueError("Both ends must agree on the flow size.")
            if rto and not sink.duplicate_ack:
                raise ValueError("A nonzero rto requires duplicate_ack.")
            if not rto and window:
                self._check_window(sink.ack_every_packets)

        # The class that PFC pauses, the event of completion, and a hook that is
        # called with each frame as it is built.
        self.priority = flow.fid if priority is None else priority
        self.action = env.event()
        self.on_frame: Callable[[Packet], None] | None = None

        # The three offsets in bytes, see the module docstring.
        self.snd_una = 0  # First unacknowledged byte.
        self.next_psn = 0  # Next byte to send, possibly a retry.
        self.bytes_emitted = 0  # First byte never sent.

        # Counters for the user: frames sent again, and timeouts.
        self.retransmissions = self.timeouts = 0

        # The retransmission timer, made at the first frame.
        self.timer: Timer | None = None

        # Whether the sender waits at the card for a turn now.
        self.waiting = False

        # The start of the latest frame in ns, from which pacing counts. Before
        # the first frame it is the time at which the flow starts.
        start = max(to_ns(env.now), to_ns(flow.start_time or 0))
        self._last_frame_ns = start

        # Take a place in the card's round and register both endpoints.
        self.place = host.tx.register(self)
        if self._hpcc is not None:
            self._hpcc.bind(mtu, self.size)
        host.senders[flow.fid] = self
        if sink is not None:
            sink.host.receivers[flow.fid] = sink

        host.next_packet_id()  # Days reserves one ID for the pacing timer token.

        # The pending tick, if any. The first one starts the flow.
        self._pacer = call_at(env, start, self._tick, start, TIMER, host.origin.draw())

    @property
    def frame_bytes(self) -> int:
        """The card can check credit before asking for a frame.

        This is the wire size in bytes of the frame at `next_psn`, telemetry
        included, or 0 if there is none.
        """
        remaining = self.size - self.next_psn
        if remaining >= self.mtu:
            return self._wire_mtu
        return remaining + self._int_bytes if remaining else 0

    def _window_at(self, rate: int) -> int:
        """Return the window in bytes at `rate` bits/s. Zero means no limit."""

        # A variable window is the given one times rate / line rate, rounded
        # down, and at least one byte.
        if not self.variable_window:
            return self.window
        assert self._dcqcn is not None
        return max(1, self.window * rate // self._dcqcn.max_rate)

    def _blocked(self) -> bool:
        """Whether every byte is sent or the window is closed.

        The window test looks at the bytes in flight before the frame, so a frame
        may cross the window's edge.
        """
        window = self._window_at(self.rate)
        return self.next_psn == self.size or bool(window and self.next_psn - self.snd_una >= window)

    def _count_frame(self, packet: Packet) -> None:
        """Take note of a frame that leaves now, before deciding about the next one."""

    def release(self) -> None:
        """Start the clocks of a controller. A collective calls this when a message may start."""

    def _check_window(self, cadence: int) -> None:
        """Without a timeout, each group must fit even after a rate cut.

        The receiver ACKs one group of `cadence` frames at a time. If the window
        closes before the last frame of a group is sent, no ACK comes, no timer
        rescues the sender, and the flow hangs.
        """

        # Only the first byte of the frame earning the ACK has to fit.
        packets = (self.size + self.mtu - 1) // self.mtu
        window = self._hpcc.min_window if self._hpcc else self._window_at(self.rate)
        if window <= (min(packets, cadence) - 1) * self.mtu:
            raise ValueError("The window must reach an ACK when rto is zero.")

        # The first group goes out before any reply can cut the rate. Later
        # groups must also fit the window at the lowest rate DCQCN can reach.
        if self.variable_window and packets > cadence:
            assert self._dcqcn is not None
            remaining = min(packets - cadence, cadence)
            floor = self._dcqcn.rate_floor
            if self._window_at(floor) <= (remaining - 1) * self.mtu:
                raise ValueError("The window must reach an ACK at the rate floor.")

    def _turn_ns(self) -> int:
        """The earliest start of the next frame, in ns, as `rate` paces it.

        Frame starts are one full MTU apart at `rate`, converting wire bytes to
        bits. SwiftRoCE replaces this with its own gap.
        """

        # The first frame has nothing to keep a distance from.
        if not self.bytes_emitted:
            return self._last_frame_ns
        return self._last_frame_ns + serialization_ns(self._wire_mtu, self.rate)

    def _decide(
        self,
        now: int,
        *,
        end_ns: int | None = None,
        feedback: Packet | None = None,
    ) -> None:
        """Apply DCQCN on demand, then wait at the card or keep one tick.

        This runs after everything that can change what the sender may do: its
        tick, its frame, a reply, a timeout. `now` is in ns. `end_ns`, given
        only for a frame just built, is when the card is free again. `feedback`
        is the reply being handled, if any.

        The outcome is one of three: the sender waits at the card for a turn, or
        it has a tick for later, or it rests because it has nothing it may send.
        """

        # DCQCN changes its rate on timers but schedules no events. Bring it up
        # to date just before the rate is read.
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

        # Rest if every byte is sent or the window is closed. Only a reply or a
        # timeout can change that.
        if self._blocked():
            waiting = False

        # Otherwise keep what is already arranged: a tick that is set stays, and
        # so does a place in the queue at the card.
        elif self._pacer is not None or (
            self.waiting and (end_ns is None or self.rate >= self.host.rate)
        ):
            # At line rate the next turn is due by the end of this full frame.
            # (Swift can ask for a longer gap, but only with a window of one
            # frame, which has closed above.)
            return
        else:
            turn = self._turn_ns()

            # A turn due by the time the card can next decide needs no tick: wait
            # at the card now. A later one gets a tick.
            waiting = turn <= (now if end_ns is None else end_ns)
            if not waiting:
                if self._hpcc is not None:
                    turn = min(turn, now + self._hpcc.base_rtt_ns)
                key = self.host.origin.draw()
                self._pacer = call_at(self.env, turn, self._tick, turn, TIMER, key)

        # Tell the card only if the sender joins or leaves its round.
        if waiting != self.waiting:
            self.waiting = waiting
            self.host.tx.set_waiting(self)

    def _tick(self, now: int) -> None:
        """Recheck the rate when the tick fires, after same-time arrivals.

        The tick was set for the rate of that moment. If the rate has dropped
        since, `_decide` finds the turn still ahead and sets a new tick.
        """
        self._pacer = None
        if self.snd_una == self.size:
            return
        self._decide(now)
        self.host.tx.reconsider(now)

    def next_frame(self, end_ns: int) -> Packet:
        """Build one frame now. The card is busy until end_ns.

        The card calls this when it gives the sender its turn.
        """

        # The frame starts at the cursor. Its packet ID is that offset.
        psn, size = self.next_psn, self.frame_bytes
        packet = Packet(
            self.env.now,
            size,
            psn,
            src=self.flow.src,
            dst=self.flow.dst,
            flow_id=self.flow.fid,
        )

        # An HPCC frame also has room for one stamp per switch.
        if self._hpcc is not None:
            packet.kind = "hpcc_data"
            packet.int_bytes = self._int_bytes
            size -= self._int_bytes  # PSNs and windows count only payload bytes.
        else:
            packet.kind = self._data_kind

        # A new ID for every attempt, and the time that the reply will echo.
        # `ect` lets switches mark the frame instead of only dropping.
        packet.uid = self.host.next_packet_id()
        packet.sent_time = self.env.now
        packet.ect = True

        # Only a receiver with selective recovery can ask for one trimmed frame.
        packet.trimmable = self._trimmable

        # A repeat takes the present label as well, not that of the first copy.
        packet.flow_label = self.flow_label

        # Advance the offsets. A frame below `bytes_emitted` is a repeat.
        first_outstanding = not self._in_flight()
        if psn < self.bytes_emitted:
            self.retransmissions += 1
            packet.retransmission = True
            self.next_psn = self._next_psn(size)
        else:
            self.next_psn = self.bytes_emitted = psn + size

        # Pace from this start, then start the timer if nothing was in flight.
        # The tick is created before the timer: their event keys, which order
        # tied events, follow Days.
        self._last_frame_ns = to_ns(self.env.now)
        self._count_frame(packet)
        self._decide(self._last_frame_ns, end_ns=end_ns)
        if first_outstanding:
            self._restart()
        if self.on_frame is not None:
            self.on_frame(packet)
        return packet

    def _next_psn(self, retry_bytes: int) -> int:
        """Go-back-N replays the entire suffix in order."""
        return self.next_psn + retry_bytes

    def _in_flight(self) -> bool:
        """Say whether the retransmission timer has something to time.

        Here any byte that was sent and not acknowledged counts, so the timer
        keeps running for the missing bytes even while a repeat waits its turn.
        SwiftRoCE replaces this rule.
        """
        return self.snd_una < self.bytes_emitted

    def _restart(self) -> None:
        """Time the oldest outstanding byte. Stop when none are in flight."""
        if not self.rto_ns:
            return
        if not self._in_flight():
            # Nothing is in flight. The next frame can reuse the queued wakeup,
            # but after the last ACK it would only prolong the run.
            if self.timer is not None and self.snd_una == self.size:
                self.timer.cancel()
            elif self.timer is not None and not self.timer.stopped:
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
        """Go back to the first unacknowledged byte and send from there again."""
        self.timeouts += 1
        self.next_psn = self.snd_una

        # Rejoin the card if possible and check whether to arm the timer.
        now = to_ns(self.env.now)
        self._decide(now)
        self._restart()
        self.host.tx.reconsider(now)

    def put(self, packet: Packet) -> None:
        """Advance cumulatively. A NACK at the frontier also requests replay.

        The host calls this when an ACK or NACK of this flow arrives. Its `ack`
        says that all bytes before that offset have arrived.
        """

        # Check the reply. After completion, late replies change nothing.
        if packet.kind == "roce_selective_ack":
            raise ValueError("Go-back-N cannot use selective RoCE feedback.")
        ack = packet.ack
        if ack is None or ack > self.bytes_emitted:
            raise ValueError("RoCE feedback must acknowledge sent bytes.")
        if self.snd_una == self.size:
            return

        # HPCC needs one stamp from every switch on the path.
        cc = self._hpcc
        if cc is not None:
            stamps = len(packet.hops)
            if not stamps or (self._hops is not None and stamps != self._hops):
                raise ValueError(
                    f"HPCC got {stamps} telemetry stamps for {self._hops or 'unknown'} switches. "
                    "Each switch output needs telemetry=True on exactly one stage."
                )

        # A reply is current if it acknowledges new bytes, or if it is a NACK
        # for the first unacknowledged one. Anything else is stale. A Swift
        # "resource_nack" (the receiver had no room) asks for a repeat too.
        nack = packet.kind in {"roce_nack", "hpcc_nack", "swift_nack", "swift_resource_nack"}
        current = ack > self.snd_una or (nack and ack == self.snd_una)
        if current:
            self.snd_una = ack

            # A NACK rewinds the cursor to the gap. An ACK only moves it forward.
            # An older copy may carry the ACK past a rewound cursor.
            self.next_psn = ack if nack else max(ack, self.next_psn)

        # Even a stale reply can echo congestion. It cannot restart the RTO.
        if cc is not None:
            cc.on_ack(ack, self.next_psn, packet.hops, nack=nack)
            self.rate, self.window = cc.pacing_rate, cc.cwnd

        # DCQCN reads the echo here. The window may have opened, so decide again,
        # restart the timeout on progress, and let the card look.
        now = to_ns(self.env.now)
        self._decide(now, feedback=packet)
        if current:
            self._restart()
        self.host.tx.reconsider(now)
        if ack == self.size:
            # A late ACK can finish a flow while a repair waits for a tick, which
            # with HPCC and Swift may be far ahead and would prolong the run. At
            # other rates the tick is near and does nothing, so let it pass.
            if self._pacer is not None and isinstance(self.congestion_control, (HPCC, Swift)):
                self._pacer.cancel()
                self._pacer = None
            self.action.succeed()


class SelectiveRoCE(RoCEPacketGenerator):
    """Pace new frames and repairs on the same card as Go-back-N.

    Like Days' executor/src/roce_selective.rs, adapt Ultra Ethernet 1.0.2
    §§3.5.11–12 to RoCE with one fixed timeout per flow.

    Each reply says which frames arrived beyond the first gap. When the timeout
    expires, the sender queues the sent frames that no reply has reported as
    "repairs", and sends them before any new data. Repairs are not held back by a
    window.

    A network with `trim=` also returns a NACK for every frame that a switch
    trimmed. The sender then repairs just this frame, without waiting for the
    timeout. Each NACK for the first missing frame counts as a retry and costs
    only a round trip, so set ``retry_limit`` to thousands with trimming.

    Take the MTU and reorder window from the sink. Set a positive ``rto`` in
    seconds for the oldest missing frame. Yield ``action`` for True on the
    final ACK or False when ``retry_limit`` retries fail to close the gap.

    Parameters
    ----------
    sink: SelectiveRoCESink
        a fresh receiver on another host. It is registered for this flow.
    retry_limit: int
        timeouts, and NACKs for the first missing frame, that are answered with
        repairs without progress in between.
        Defaults to 3. The next one gives up.
    cc: DCQCN, NSCC or None
        a congestion controller. Defaults to None. HPCC is not supported. NSCC
        sets the window, which then holds repairs back too, and paces at the
        slower link of the two hosts.

    The other parameters are those of `RoCEPacketGenerator`, but `rto` must be
    positive.
    """

    accepts_reordering = True
    _trimmable = True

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
        cc: DCQCN | NSCC | None = None,
        variable_window: bool = False,
    ) -> None:
        # Both ends must fit each other, and be unused. The checks come before
        # the base class takes a place at the card.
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
        if host.trim is not None:
            self._check_trim(host.trim, sink, cc)

        # NSCC has a window and no rate of its own.
        nscc = cc if isinstance(cc, NSCC) else None
        if isinstance(cc, NSCC):
            if rate is not None or window or variable_window:
                raise ValueError("NSCC sets its own window, and paces at the rate of the link.")
            rate, cc = min(host.rate, sink.host.rate), None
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

        # Register the receiver, and limit new data to its reorder window.
        sink.host.receivers[flow.fid] = sink
        sink._bound = True
        self.reorder_packets = sink.reorder_packets

        # Timeouts since the last progress, and whether the sender gave up.
        self.retry_limit, self.retry_count = retry_limit, 0
        self.exhausted = False

        # What the receiver reported, and what is queued to be sent again.
        self._acked: set[int] = set()  # Received beyond the first gap.
        self._repairs: deque[int] = deque()  # In increasing PSN order.

        # NSCC, and what it needs to know of each frame on its way.
        self._nscc = nscc
        self._records: dict[int, Record] = {}
        if nscc is not None:
            self.congestion_control = nscc
            nscc.start(self.rate, self.mtu, self._last_frame_ns, trimming=host.trim is not None)

    def _window_at(self, rate: int) -> int:
        """Repairs bypass both windows. New frames must fit both."""
        if self._repairs:
            return 0

        # The tighter of the reorder window and the byte window, if there is one.
        limit = self.reorder_packets * self.mtu
        return min(limit, super()._window_at(rate) or limit)

    def _blocked(self) -> bool:
        """The window of NSCC holds back repairs and new frames alike."""
        nscc = self._nscc
        return super()._blocked() or (nscc is not None and not nscc.can_send())

    def release(self) -> None:
        if self._nscc is not None:
            self._nscc.release(to_ns(self.env.now))

    def _count_frame(self, packet: Packet) -> None:
        if self._nscc is not None:
            psn = packet.packet_id
            record = self._records.get(psn)
            resends = 0 if record is None else min(2, record[1] + 1)
            self._records[psn] = self._last_frame_ns, resends
            self._nscc.on_send(int(packet.size))

    def _wire_size(self, psn: int) -> int:
        """The bytes of the frame that starts at `psn`. The last one can be short."""
        return min(self.mtu, self.size - psn)

    def _next_psn(self, retry_bytes: int = 0) -> int:
        """Remove the sent repair and skip any acknowledged while waiting.

        Return the next cursor: the first repair still needed, or else the first
        byte never sent. A nonzero `retry_bytes` says that a repair was just
        sent.
        """
        if retry_bytes:
            self._repairs.popleft()
        while self._repairs:
            psn = self._repairs[0]
            if psn >= self.snd_una and psn not in self._acked:
                return psn
            self._repairs.popleft()
        return self.bytes_emitted

    def _acknowledge(self, reply: SelectiveAck, ack: int) -> bool:
        """Even old reports add evidence. A missing bit never withdraws it.

        `ack` is the reply's cumulative byte offset. Return whether `snd_una`
        advanced.
        """

        # The reply's packet_id names the frame whose arrival caused it.
        trigger = reply.packet_id
        if not 0 <= trigger < self.bytes_emitted or trigger % self.mtu:
            raise ValueError("Selective ACK must name a sent frame.")

        # Note every frame that the reply shows to have arrived.
        old = self.snd_una
        for psn in (trigger, *reply.sack):
            if old <= psn < self.bytes_emitted:
                self._acked.add(psn)

        # Move the frontier one frame at a time over what is acknowledged, either
        # cumulatively or individually. The last frame may be short.
        while self.snd_una < ack or self.snd_una in self._acked:
            self._acked.discard(self.snd_una)
            self.snd_una = min(self.size, self.snd_una + self.mtu)

        # Progress starts the count of retries afresh.
        if self.snd_una > old:
            self.retry_count = 0
        return self.snd_una > old

    @staticmethod
    def _check_trim(trim: Trim, sink: SelectiveRoCESink, cc: DCQCN | NSCC | None) -> None:
        """Refuse settings with which trimming could not work."""
        if isinstance(cc, DCQCN):
            # It would not slow down, and the headers would fill the link.
            raise ValueError("DCQCN reads only marks and does not see that a packet was trimmed.")
        if sink.mtu <= trim.size:
            raise ValueError("A trimmed packet must be smaller than a full frame.")
        assert trim.control_capacity is not None
        if sink.ack_size > trim.control_capacity:
            raise ValueError("A reply must fit into the queue of control packets.")

    def _outstanding(self, psn: int) -> bool:
        """Whether a frame was sent and no reply has reported it."""
        return self.snd_una <= psn < self.bytes_emitted and psn not in self._acked

    def _negative(self, nack: SelectiveNack) -> bool:
        """Queue the one frame that a NACK names (Ultra Ethernet 1.1, section 3.5.12.7).

        Return whether it was newly queued.
        """
        psn = nack.packet_id
        if not self._outstanding(psn) or psn in self._repairs:
            return False

        # NACKs for the first missing frame count as retries, like timeouts.
        if psn == self.snd_una:
            if self.retry_count >= self.retry_limit:
                self.exhausted = True
                self._repairs.clear()
                return False
            self.retry_count += 1
        self._repairs.insert(bisect_left(self._repairs, psn), psn)
        return True

    def _settle(self, restart: bool, feedback: Packet | None = None) -> None:
        """Finish a reply or a timeout: end the flow or go on, then set the timer."""

        # The cursor moves to the first repair, or to the new data.
        now = to_ns(self.env.now)
        self.next_psn = self._next_psn()
        if self.exhausted or self.snd_una == self.size:
            # The end. Freeze DCQCN's rate: a final ACK comes before timers due
            # at this instant, giving up (on a timeout) after them.
            cc = self._dcqcn
            if cc is not None:
                cc.advance(now, inclusive=feedback is None)
                self.rate = cc.rate

            # Leave the card, drop the tick and report success or failure.
            if self.waiting:
                self.waiting = False
                self.host.tx.set_waiting(self)
            if self._pacer is not None:
                self._pacer.cancel()
                self._pacer = None
            self.action.succeed(not self.exhausted)
        else:
            self._decide(now, feedback=feedback)

        # With nothing left to time, remove the timer. Otherwise restart it only
        # if asked: after progress or a timeout.
        if self.exhausted or self.snd_una == self.bytes_emitted:
            assert self.timer is not None
            self.timer.cancel()
        elif restart:
            self._restart()
        self.host.tx.reconsider(now)

    def _timeout(self, _: int) -> None:
        """Queue every remaining hole, or give up after retry_limit tries."""
        self.timeouts += 1
        if self.retry_count == self.retry_limit:
            self.exhausted = True
            self._repairs.clear()
        else:
            self.retry_count += 1

            # Every frame that was sent and not reported is a repair.
            sent = range(self.snd_una, self.bytes_emitted, self.mtu)
            waiting = set(self._repairs)
            self._repairs = deque(psn for psn in sent if psn not in self._acked)

            # A frame that already waited to be repeated was lost before.
            if self._nscc is not None:
                for psn in self._repairs:
                    if psn not in waiting:
                        self._nscc.on_inferred_loss(self._wire_size(psn))
        self._settle(restart=True)

    def put(self, packet: Packet) -> None:
        """Restart the timeout only for cumulative progress."""

        # Late replies, after success or giving up, are ignored.
        if self.action.triggered:
            return

        if isinstance(packet, SelectiveNack):
            psn = packet.packet_id
            if not 0 <= psn < self.bytes_emitted or psn % self.mtu:
                raise ValueError("A selective NACK must name a sent frame.")

            # The path is congested if a switch before the last one had no room (reason 1). The last
            # link is on every path, so there only a mark counts (section 3.6.12.3, `OnNACK`).
            spray = self.host.spray_feedback.get(self.flow.fid)
            value = packet.spray_value
            if (
                spray is not None
                and value is not None
                and self._outstanding(psn)
                and (packet.reason == 1 or packet.ece)
            ):
                spray.penalize(value, to_ns(self.env.now))

            # Every NACK that queues a repair starts the timer again.
            queued = self._negative(packet)
            if queued and self._nscc is not None:
                now, size = to_ns(self.env.now), self._wire_size(psn)
                self._nscc.on_nack(now, size, packet.retransmission, self._records[psn])
            self._settle(queued, packet)
            return

        # The cumulative offset must be a frame boundary within the sent bytes.
        ack = packet.ack
        if (
            ack is None
            or not 0 <= ack <= self.bytes_emitted
            or (ack != self.size and ack % self.mtu)
        ):
            raise ValueError("Selective feedback must refer to sent whole frames.")
        if not isinstance(packet, SelectiveAck):
            raise ValueError("Expected a selective RoCE ACK.")

        # NSCC measures with the record that the frame had before this ACK.
        old = self.snd_una
        record = self._records.get(packet.packet_id)
        progress = self._acknowledge(packet, ack)
        if self._nscc is not None:
            self._tell_nscc(self._nscc, packet, record, old)

        # A report without progress leaves the running timeout alone.
        self._settle(progress, packet)

    def _tell_nscc(
        self, nscc: NSCC, reply: SelectiveAck, record: Record | None, old_una: int
    ) -> None:
        """Give NSCC an ACK that has just been applied. `old_una` is the frontier before it."""

        # Forget the frames that it acknowledged.
        for psn in (reply.packet_id, *reply.sack, *range(old_una, self.snd_una, self.mtu)):
            self._records.pop(psn, None)

        # Repairs that are no longer needed were taken for lost by mistake.
        needed = [psn for psn in self._repairs if self._outstanding(psn)]
        if len(needed) < len(self._repairs):
            taken = set(self._repairs).difference(needed)
            nscc.on_unmark(sum(self._wire_size(psn) for psn in taken))
            self._repairs = deque(needed)

        nscc.on_ack(
            to_ns(self.env.now),
            reply.received_units,
            reply.ece,
            reply.retransmission,
            reply.turnaround_ns or 0,
            record,
        )
