"""The rules of TCP with selective acknowledgments (SACK), in whole bytes and nanoseconds.

A plain ACK names only the first missing byte. After several losses in one window the sender then
learns of one hole per round trip. With SACK the receiver also reports which later bytes have
arrived. The sender can fill all holes in one round trip, and never repeats what has arrived.

The receiver follows RFC 2018 §4, and the sender RFC 6675 §§4 and 5. The sender keeps a
"scoreboard" of the reported bytes. From it, it estimates how many bytes are still in the network
(the RFC calls this `pipe`), and sends whenever that estimate is a segment or more below the
congestion window. The congestion control (Reno, CUBIC or DCTCP) still decides how large the window
is, how far a loss cuts it and how it grows.

This module only decides. `ns/packet/tcp_sack.py` sends the packets and runs the timer.

A range (start, end) is the bytes from start to end - 1. The RFC names the last byte of a set where
this module names the first byte after it, so each such variable is one more than in the RFC.
"""

from collections.abc import Callable, Iterator
from typing import Literal, NamedTuple

from ns.flow.cc import CongestionControl, TCPReno
from ns.flow.cubic import TCPCubic
from ns.flow.dctcp import DCTCP
from ns.utils.schedule import NS_PER_SECOND, seconds

type Range = tuple[int, int]

# RFC 6675 §2: "defined to be 3 duplicate acknowledgments".
DUP_THRESH = 3

# RFC 2018 §3: n blocks take 8n + 2 bytes, and an ACK has 40 bytes for options.
MAX_BLOCKS = 4

# RFC 6298 (2.5): the largest retransmission timeout.
MAX_RTO_NS = 60 * NS_PER_SECOND


def option_bytes(blocks: int) -> int:
    """Return the size of the SACK option: 8n + 2 bytes, filled up to 32-bit words.

    Without blocks there is no option.
    """
    return 0 if blocks == 0 else (8 * blocks + 2 + 3) // 4 * 4


# Ranges


def _join(start: int, end: int, ranges: list[Range]) -> tuple[Range, list[Range]]:
    """Join a range with all that overlap it or touch it. Return it and the others, in order."""
    others = []
    new_start, new_end = start, end
    for a, b in ranges:
        if a <= end and start <= b:
            new_start, new_end = min(new_start, a), max(new_end, b)
        else:
            others.append((a, b))
    return (new_start, new_end), others


def byte_count(ranges: list[Range]) -> int:
    """Return the number of bytes in separate ranges."""
    return sum(end - start for start, end in ranges)


# The receiver: RFC 2018 §4


class SackReceiver:
    """Remember what has arrived, and which blocks to report.

    Attributes
    ----------
    frontier: int
        the first byte that has not arrived (RCV.NXT). It is the ACK number.
    held: list
        the separate ranges beyond it. The first is the one that the latest segment belongs to, and
        the others follow by the time at which they were last the first one.
    """

    def __init__(self, frontier: int = 0, held: list[Range] | None = None) -> None:
        self.frontier = frontier
        self.held: list[Range] = [] if held is None else list(held)

    def receive(self, start: int, end: int) -> None:
        """Take in the bytes from `start` to `end - 1`."""
        # Nothing at or beyond the frontier: nothing changes.
        if end <= start or end <= self.frontier:
            return

        block, others = _join(start, end, self.held)
        if start <= self.frontier:
            # No gap before the segment: the frontier moves, over every block that it reaches.
            self.frontier, self.held = block[1], others
        else:
            # Beyond a gap: the first block "MUST specify the contiguous block of data containing
            # the segment which triggered this ACK", also if the receiver already had it.
            self.held = [block, *others]

    @property
    def blocks(self) -> list[Range]:
        """The blocks for the next ACK: as many as fit."""
        return self.held[:MAX_BLOCKS]


# The scoreboard: RFC 6675 §4. Its ranges are separate and ascending.


def beyond(una: int, sacked: list[Range]) -> list[Range]:
    """Drop what has been acknowledged cumulatively, below `una`."""
    return [(max(start, una), end) for start, end in sacked if una < end]


def update(una: int, nxt: int, sacked: list[Range], blocks: list[Range]) -> list[Range]:
    """Update (): mark the bytes of each block that lie between `una` and `nxt`."""
    sacked = beyond(una, sacked)
    for start, end in blocks:
        start, end = max(start, una), min(end, nxt)
        if start < end:
            block, others = _join(start, end, sacked)
            sacked = sorted([block, *others])
    return sacked


def holes(una: int, nxt: int, sacked: list[Range]) -> Iterator[Range]:
    """Yield the ranges between `una` and `nxt` that are not SACKed, in ascending order."""
    for start, end in sacked:
        if una < start:
            yield una, start
        una = end
    if una < nxt:
        yield una, nxt


def is_lost(smss: int, sacked: list[Range], seq: int) -> bool:
    """IsLost (): three SACKed ranges, or more than two segments of SACKed bytes, lie above `seq`.

    The answer is the same for all bytes of a hole. If a byte is not lost, no later one is.
    """
    above = 0

    # From the top, because the first few ranges usually decide.
    for count, (start, end) in enumerate(reversed(sacked), 1):
        if end <= seq + 1:
            break
        above += end - max(start, seq + 1)
        if count >= DUP_THRESH or above > (DUP_THRESH - 1) * smss:
            return True

    return False


def pipe(
    smss: int, sacked: list[Range], una: int, nxt: int, high_rxt: int, presumed_lost: int
) -> int:
    """SetPipe (): estimate how many bytes are in the network.

    A byte that is not SACKed counts once if it is not lost, and once if it was sent again, that is
    if it lies below `high_rxt`. After a timeout every byte below `presumed_lost` counts as lost.
    Pass 0 for the function of the RFC.
    """
    total = 0
    for start, end in holes(una, nxt, sacked):
        if not is_lost(smss, sacked, start):
            total += max(0, end - max(start, presumed_lost))
        total += max(0, min(end, high_rxt) - start)
    return total


# The congestion control


class SackControl:
    """Tell a congestion control about ACKs and losses in the way that fits RFC 6675.

    The controllers of ns.py add three segments to the window when a fast recovery begins, and one
    for every further duplicate ACK. This "inflation" stands for the segments that have left the
    network. With SACK, `pipe` already leaves them out. So here a recovery sets the window to the
    new threshold (step 4.2), and it stays there until the recovery ends. Cut, growth and the answer
    to a timeout are those of the controller.

    Attributes
    ----------
    duplicate_acks: int
        DupAcks of the RFC.
    recovery_point: int
        RecoveryPoint + 1, or 0 once an ACK beyond it has arrived.
    in_recovery: bool
        whether the sender is in a loss recovery.
    """

    def __init__(self, cc: CongestionControl) -> None:
        if not isinstance(cc, (TCPReno, TCPCubic)):
            raise TypeError("TCP with SACK needs TCPReno, TCPCubic or DCTCP.")
        self.cc: TCPReno | TCPCubic = cc
        self._cubic = cc if isinstance(cc, TCPCubic) else None
        self._dctcp = cc if isinstance(cc, DCTCP) else None

        self.duplicate_acks = 0
        self.recovery_point = 0
        self.in_recovery = False

        # A timeout may leave the window at the threshold (see `timeout`).
        self._slow_start_is_over = False

    @property
    def window(self) -> int:
        """The congestion window in whole bytes."""
        return int(self.cc.cwnd) if self._cubic is None else self._cubic.cwnd_bytes

    @property
    def is_cubic(self) -> bool:
        return self._cubic is not None

    def _tell_dctcp(self) -> None:
        """DCTCP keeps its own copy of the recovery state, which its answer to marks depends on."""
        if self._dctcp is not None:
            self._dctcp.duplicate_acks = self.duplicate_acks
            self._dctcp.in_fast_recovery = self.in_recovery
            self._dctcp.recovery_high_sequence = self.recovery_point

    def enter(self, flight: int, high: int, now_ns: int, *, already_cut: bool) -> None:
        """Steps (4.1) and (4.2): a recovery up to `high` begins, with `flight` bytes outstanding.

        With `already_cut`, DCTCP has cut this window of data at marks, and does not cut it again
        (RFC 8257 §3.5).
        """
        self.in_recovery, self.recovery_point = True, high
        cc = self.cc
        if already_cut:
            cc.ca_credit = 0
        else:
            cc.set_before_control(seconds(now_ns), flight)
            cc.consecutive_dupacks_received()

            # Take the three segments out again.
            if self._cubic is not None:
                self._cubic.cwnd_scaled = min(self._cubic._limit, self._cubic.ssthresh_scaled)
            else:
                cc.cwnd = cc.ssthresh
        self._tell_dctcp()

    def new_ack(
        self, acked: int, ack: int, nxt: int, now_ns: int, rtt_ns: int, *, ece: bool
    ) -> bool:
        """An ACK of `acked` new bytes, outside a recovery or at its end.

        Return whether DCTCP cut its window at marks. `nxt` is SND.NXT when the ACK arrives.
        """
        self.duplicate_acks = 0
        cc = self.cc

        # Slow start ends with this ACK without growth, and byte counting starts from zero.
        if self._slow_start_is_over:
            cc.ca_credit = -acked
            self._slow_start_is_over = False

        cut = False
        if (dctcp := self._dctcp) is not None:
            # The observation window closes with marks, and no loss takes precedence.
            cut = not self.recovery_point and ack > dctcp.window_end
            cut = cut and (ece or dctcp.bytes_marked > 0)
            dctcp._last_ack = ack - acked
            dctcp.on_ack(now_ns, ack, nxt, ece)
        else:
            # CUBIC averages the round-trip time here, also at the end of a recovery.
            if not self.in_recovery or self._cubic is not None:
                cc.ack_received_bytes(acked, seconds(rtt_ns), seconds(now_ns))
            if self.in_recovery:
                if self._cubic is not None:
                    self._cubic.dupack_over(seconds(now_ns))
                else:
                    cc.dupack_over()

        self.in_recovery = False
        if self.recovery_point < ack:
            self.recovery_point = 0
        self._tell_dctcp()
        return cut

    def partial_ack(
        self, acked: int, ack: int, nxt: int, now_ns: int, rtt_ns: int, *, ece: bool
    ) -> None:
        """An ACK of new bytes that does not reach the recovery point. The window stays."""
        self.duplicate_acks = 0
        if self._cubic is not None:
            # In a recovery this only averages the round-trip time.
            self._cubic.ack_received_bytes(acked, seconds(rtt_ns), seconds(now_ns))
        elif self._dctcp is not None:
            self._dctcp._observe(acked, ack, nxt, ece)
        self._tell_dctcp()

    def timeout(self, flight: int, high: int, now_ns: int, *, may_rise: bool, hold: bool) -> None:
        """The timer expired: a window of one segment, and a recovery point at `high`.

        The new threshold is that of the controller, but not above the present one unless
        `may_rise`. With `hold` it stays.
        """
        self.duplicate_acks, self.in_recovery, self.recovery_point = 0, False, high
        cc, cubic = self.cc, self._cubic
        cc.set_before_control(seconds(now_ns), flight)

        # CUBIC counts in its own units.
        if cubic is not None:
            present, prior = cubic.ssthresh_scaled, cubic.w_last_max_scaled
            cubic.timer_expired()
            if hold:
                # The threshold is not set again, so the window from before it is still that one.
                cubic.w_last_max_scaled = prior
            if hold or (not may_rise and present < cubic.ssthresh_scaled):
                cubic.ssthresh_scaled = present
        else:
            present = cc.ssthresh
            cc.timer_expired()
            if hold or (not may_rise and present < cc.ssthresh):
                cc.ssthresh = present

            # Marks can have brought the threshold of DCTCP down to one segment, which is also the
            # window now. It is still slow start, until the next ACK of new bytes.
            self._slow_start_is_over = cc.cwnd >= cc.ssthresh
        self._tell_dctcp()


# The sender: RFC 6675 §5


class Segment(NamedTuple):
    """A segment to send now. `again` says that its bytes were sent before."""

    start: int
    size: int
    again: bool


type Mode = Literal["ordinary", "recovery", "after_timeout"]


class SackSender:
    """Decide what a TCP sender with SACK sends at its start, at each ACK and at each timeout.

    `begin`, `on_ack` and `on_timeout` return the segments to send now, in order. Then `timer_ns`
    says when the retransmission timer expires.

    Attributes
    ----------
    total: int
        the size of the flow in bytes.
    una, nxt: int
        SND.UNA, the oldest byte not acknowledged, and SND.NXT, the next new byte.
    sacked: list
        the scoreboard.
    high_rxt: int
        HighRxt + 1: the end of what has been sent again in this recovery.
    rescue_rxt: int
        RescueRxt + 1: an ACK must pass it before a rescue segment may go.
    limited: int
        the bytes that Limited Transmit sent since the last ACK of new bytes.
    by_timer: int
        the end of the last segment that the timer sent again.
    marked: int
        SND.NXT when DCTCP last cut its window at marks.
    rto_ns: int
        the retransmission timeout. The caller sets it from the round-trip times.
    timer_ns: int or None
        when the retransmission timer expires, if it runs.
    timer_restarted: bool
        whether the last call set the timer anew, perhaps to the same time.
    """

    def __init__(self, total: int, cc: CongestionControl) -> None:
        self.total = total
        self.control = SackControl(cc)
        self.smss = cc.mss
        self.una = self.nxt = 0
        self.sacked: list[Range] = []
        self.high_rxt = self.rescue_rxt = 0
        self.limited = self.by_timer = self.marked = 0
        self.rto_ns = NS_PER_SECOND
        self.timer_ns: int | None = None
        self.timer_restarted = False

    @property
    def departure_ns(self) -> int | None:
        """When the next segment leaves without an ACK or a timeout. Only BBR has such a time."""
        return None

    def on_tick(self, now_ns: int) -> list[Segment]:
        """The time `departure_ns` has come."""
        raise NotImplementedError

    @property
    def mode(self) -> Mode:
        """What the sender is doing.

        After a timeout no recovery may begin until everything that was sent by then is
        acknowledged (§5.1).
        """
        if self.control.in_recovery:
            return "recovery"
        if self.una < self.control.recovery_point:
            return "after_timeout"
        return "ordinary"

    # What to send next

    def _unsacked(self, start: int) -> Range | None:
        """The first byte from `start` on that is not SACKed, and the end of its hole."""
        for a, b in holes(self.una, self.nxt, self.sacked):
            if start < b:
                return max(a, start), b
        return None

    def _resend(self, start: int, end: int) -> Segment:
        """Send up to a segment again, and note its end.

        It ends before a SACKed byte, and before a byte that was never sent.
        """
        self.high_rxt = min(start + self.smss, end)
        return Segment(start, self.high_rxt - start, True)

    def _new_data(self) -> Segment | None:
        """The next segment of new data, if the flow has any left."""
        if self.nxt >= self.total:
            return None
        start, self.nxt = self.nxt, min(self.nxt + self.smss, self.total)
        return Segment(start, self.nxt - start, False)

    def _next_seg(self) -> Segment | None:
        """NextSeg (), by the numbers of §4."""
        hole = self._unsacked(self.high_rxt)

        # Only holes below the highest SACKed byte count for (1) and (3).
        if hole is not None and not (self.sacked and hole[0] < self.sacked[-1][1]):
            hole = None

        # (1) The first of them that is lost and was not sent again yet. If this one is not lost,
        # no later one is.
        if hole is not None and is_lost(self.smss, self.sacked, hole[0]):
            return self._resend(*hole)

        # (2) New data.
        if (segment := self._new_data()) is not None:
            return segment

        # (3) The same hole, although nothing says yet that it is lost.
        if hole is not None:
            return self._resend(*hole)

        # (4) Once per recovery, the last bytes that are not SACKed. No later data is left whose
        # arrival could reveal their loss. HighRxt stays.
        if self.rescue_rxt < self.una:
            last = None
            for last in holes(self.una, self.nxt, self.sacked):
                pass
            if last is not None:
                self.rescue_rxt = self.control.recovery_point
                start = max(last[0], last[1] - self.smss)
                return Segment(start, last[1] - start, True)

        return None

    def _next_hole(self) -> Segment | None:
        """After a timeout: each hole below the recovery point once, in order, then new data.

        §5.1 leaves this choice open.
        """
        hole = self._unsacked(self.high_rxt)
        if hole is not None and hole[0] < self.control.recovery_point:
            return self._resend(hole[0], min(hole[1], self.control.recovery_point))
        return self._new_data()

    def _next_limited(self) -> Segment | None:
        """Limited Transmit sends only new data, and counts it."""
        segment = self._new_data()
        if segment is not None:
            self.limited += segment.size
        return segment

    # How much to send

    def _transmit(
        self, choose: Callable[[], Segment | None], high_rxt: int, presumed_lost: int = 0
    ) -> list[Segment]:
        """Send while `pipe` leaves room in the window for a whole segment (steps C.1 to C.5)."""
        in_pipe = pipe(self.smss, self.sacked, self.una, self.nxt, high_rxt, presumed_lost)
        sent: list[Segment] = []
        while in_pipe + self.smss <= self.control.window:
            segment = choose()
            if segment is None:
                break
            sent.append(segment)
            in_pipe += segment.size
        return sent

    def recover_more(self) -> list[Segment]:
        """Step (C)."""
        return self._transmit(self._next_seg, self.high_rxt)

    def refill(self) -> list[Segment]:
        """The same after a timeout, where all bytes below the recovery point count as lost."""
        return self._transmit(self._next_hole, self.high_rxt, self.control.recovery_point)

    def limited_transmit(self) -> list[Segment]:
        """Step (3): a new segment for each of the first two duplicates (RFC 3042).

        No byte counts as sent again (3.1).
        """
        return self._transmit(self._next_limited, self.una)

    def fill(self) -> list[Segment]:
        """Outside a recovery: new data while less than a window is outstanding (RFC 5681 §2).

        CUBIC waits until a whole segment fits. Reno and DCTCP also send a shorter one.
        """
        sent: list[Segment] = []
        while self.nxt < self.total:
            room = self.control.window - (self.nxt - self.una)
            size = min(self.smss, self.total - self.nxt)
            if room < (size if self.control.is_cubic else 1):
                break
            size = min(size, room)
            sent.append(Segment(self.nxt, size, False))
            self.nxt += size
        return sent

    def enter(self, now_ns: int) -> list[Segment]:
        """Step (4): cut the window and send the first missing segment again, whatever `pipe` is.

        The bytes of Limited Transmit do not count as outstanding here (4.2).
        """
        first = self._unsacked(self.una) or (self.una, self.nxt)
        flight = self.nxt - self.una - self.limited
        self.control.enter(flight, self.nxt, now_ns, already_cut=self.una < self.marked)

        # (4.3), then (4.4) and (4.5).
        segment = self._resend(*first)
        self.rescue_rxt = self.high_rxt
        return [segment, *self.recover_more()]

    # What makes the sender act

    def begin(self, now_ns: int) -> list[Segment]:
        """The flow starts."""
        sent = self.fill()
        self._set_timer(now_ns, False, sent)
        return sent

    def on_ack(
        self, ack: int, blocks: list[Range], now_ns: int, rtt_ns: int, ece: bool = False
    ) -> list[Segment]:
        """Handle one ACK, in the order of RFC 6675 §5.

        `ack` is the first byte that the receiver is missing, `blocks` what it reports beyond, and
        `ece` whether it echoes a mark. `rtt_ns` is the time since the segment that caused this ACK
        was sent, at least 1.
        """
        ack = min(ack, self.nxt)
        mode_before = self.mode
        una = max(self.una, ack)

        # Update () for every ACK, even one that is older than the last. Does it report bytes that
        # were neither acknowledged nor SACKed before?
        known = byte_count(beyond(una, self.sacked))
        sacked = update(una, self.nxt, self.sacked, blocks)
        reports_new = known < byte_count(sacked)

        # New bytes are acknowledged cumulatively.
        advanced = self.una < ack
        if advanced:
            self._advance(ack, now_ns, rtt_ns, ece)
        self.sacked = sacked

        if mode_before == "recovery":
            # (A) The recovery is over, or (B) and (C). `_advance` has left it in the first case.
            sent = self.recover_more() if self.una < self.control.recovery_point else self.fill()
        else:
            sent = self._outside_recovery(reports_new, advanced, now_ns)

        self._set_timer(now_ns, advanced, sent)
        return sent

    def _advance(self, ack: int, now_ns: int, rtt_ns: int, ece: bool) -> None:
        """New bytes are acknowledged: tell the controller, and move SND.UNA."""
        acked = ack - self.una
        if self.mode == "recovery" and ack < self.control.recovery_point:
            self.control.partial_ack(acked, ack, self.nxt, now_ns, rtt_ns, ece=ece)
        elif self.control.new_ack(acked, ack, self.nxt, now_ns, rtt_ns, ece=ece):
            self.marked = self.nxt
        self.una = ack
        self.limited = 0

    def _outside_recovery(self, duplicate: bool, advanced: bool, now_ns: int) -> list[Segment]:
        """Steps (1) to (3), after a timeout and otherwise.

        For the RFC, a duplicate is an ACK that reports newly arrived bytes, also if it
        acknowledges new bytes as well.
        """
        if duplicate:
            self.control.duplicate_acks += 1

        if self.mode == "after_timeout":
            return self.refill()

        if duplicate:
            # (1) and (2) lead to (4).
            if self.control.duplicate_acks >= DUP_THRESH or is_lost(
                self.smss, self.sacked, self.una
            ):
                return self.enter(now_ns)

            # First what the window allows, so that (3) counts only what goes beyond it.
            opened = self.fill() if advanced else []
            return opened + self.limited_transmit()

        return self.fill() if advanced else []

    def on_timeout(self, now_ns: int) -> list[Segment]:
        """The timer expired: forget the scoreboard and send only the segment at SND.UNA again.

        See RFC 6675 §5.1, RFC 2018 §5 and RFC 6298 (5.4) to (5.6).
        """
        # The expiry of an earlier timer.
        if self.timer_ns != now_ns:
            self.timer_restarted = False
            return []

        # A timeout in a recovery, or before the end of an earlier one, means that a retransmission
        # was lost (RFC 5681 §4.3). SND.UNA stands still then while new data goes on, so only the
        # window limits what is in the network.
        flight = self.nxt - self.una
        ordinary = self.mode == "ordinary"
        if not ordinary:
            flight = min(flight, self.control.window)

        # If the timer has sent this segment again already, the threshold is held (§3.1).
        hold = self.una < self.by_timer
        self.control.timeout(flight, self.nxt, now_ns, may_rise=ordinary, hold=hold)

        self.sacked = []
        self.limited = 0
        self.rto_ns = min(MAX_RTO_NS, 2 * self.rto_ns)
        sent = [self._resend(self.una, self.nxt)]
        self.by_timer = self.high_rxt
        self._set_timer(now_ns, True, sent)
        return sent

    def _set_timer(self, now_ns: int, restart: bool, sent: list[Segment]) -> None:
        """RFC 6298 §5: one timer for the oldest byte.

        It restarts at an ACK of new bytes and at a timeout (`restart`), and also when the segment
        at SND.UNA is sent again, so that a full timeout follows its last transmission.
        """
        self.timer_restarted = False
        if self.nxt <= self.una:
            self.timer_ns = None
        elif restart or self.timer_ns is None or any(s.start == self.una for s in sent):
            self.timer_ns = now_ns + self.rto_ns
            self.timer_restarted = True
