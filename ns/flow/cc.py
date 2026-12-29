"""Shared congestion control for loss-based TCP variants, and TCP Reno.

The congestion window (`cwnd`) is how many bytes a sender may have "in flight": sent, but not yet
acknowledged. A controller changes the window in response to what comes back. Loss-based means that
it takes a lost packet, and nothing else, as the sign that the network is congested.

Reno starts in "slow start", where the window grows by the bytes that are acknowledged, so it about
doubles every round trip (RTT). Once it reaches `ssthresh`, the slow-start threshold, it is in
"congestion avoidance" and grows by about one segment per round trip. A segment is the most data one
packet carries, `mss` bytes. Three duplicate ACKs (the receiver asking for the same byte again)
reveal one lost segment: the sender resends it at once ("fast retransmit"), sets the threshold to
half of what was in flight, and stays in "fast recovery" until the hole is filled. A retransmission
timeout is a worse sign: the window falls back to one segment and slow start begins again.

Windows, flight sizes, and ACK credit are bytes. The transport, meaning the TCP sender in
`ns/packet/tcp_generator.py`, owns recovery frontiers (up to which byte a recovery lasts);
controllers choose the window response to each feedback event.
"""

from __future__ import annotations

from abc import abstractmethod
from collections.abc import Callable
from enum import Enum, auto
from fractions import Fraction
from typing import Any, Final, Literal


class LossEvent(Enum):
    """Enumerates the two canonical loss signals in TCP."""

    FAST_LOSS = auto()
    TIMEOUT = auto()


class CongestionControl:
    """Base class for congestion control, supplying TCPPacketGenerator with its decisions.

    The sender calls one method per event and then reads `cwnd`:

    * `set_before_control`, just before feedback, with the time and the bytes in flight.
    * `ack_received_bytes`, when an ACK acknowledges new data outside fast recovery. CUBIC also gets
      it during recovery, to measure the round-trip time.
    * `consecutive_dupacks_received`, at the third duplicate ACK: enter fast recovery. This does not
      happen again until the data in flight at the last loss has been passed.
    * `more_dupacks_received`, at each further duplicate ACK during fast recovery.
    * `partial_ack_received`, when an ACK in fast recovery acknowledges some new data, but not all
      that was in flight when recovery began.
    * `dupack_over`, when an ACK covers all of it: leave fast recovery.
    * `timer_expired`, when the retransmission timer fires. If the segment that it is for belongs to an
      earlier loss that is still being repaired, `retransmission_lost` comes just before.

    `DCTCP` is the exception: the sender hands it each ACK and timeout through methods of its own.

    Parameters
    ----------
    mss: int
        maximum segment size in bytes. Defaults to 512.
    cwnd: int
        initial congestion window in bytes. Defaults to 512, which is one default segment.
    ssthresh: int
        initial slow-start threshold in bytes. Defaults to 65535.
    debug: bool
        whether to print more verbose debug information. Defaults to False.
    """

    def __init__(
        self,
        mss: int = 512,
        cwnd: int = 512,
        ssthresh: int = 65535,
        debug: bool = False,
    ) -> None:
        # Bytes of data in a full segment.
        self.mss = mss

        # The window and the slow-start threshold, both in bytes.
        self.cwnd: float = cwnd
        self.ssthresh: float = ssthresh

        self.debug = debug

    def __repr__(self) -> str:
        return f"cwnd: {self.cwnd}, ssthresh: {self.ssthresh}"

    @abstractmethod
    def ack_received(self, rtt: float | None = 0, current_time: float = 0) -> None:
        """Actions to be taken when a new ack has been received."""

    def ack_received_bytes(
        self, acknowledged_bytes: int, rtt: float | None, current_time: float
    ) -> None:
        """Bridge byte feedback to controllers with the older two-argument API.

        `rtt` and `current_time` are in seconds. ``rtt=None`` means no fresh transport sample;
        numeric zero is a valid zero-delay sample. Older controllers use zero for an unknown sample.
        """
        # Such a controller cannot use the byte count, so it is left out.
        self.ack_received(0 if rtt is None else rtt, current_time)

    def timer_expired(self, packet: object | None = None) -> None:
        """Actions to be taken when a timer expired."""
        raise NotImplementedError("timer_expired must be implemented by subclasses.")

    def retransmission_lost(self, in_fast_recovery: bool) -> None:
        """Optional hook just before `timer_expired`: an earlier loss is not yet repaired.

        Either a fast recovery goes on, or the oldest missing byte was sent before an earlier timeout.
        """
        _ = in_fast_recovery

    def dupack_over(self) -> None:
        """Actions to be taken when a new ack is received after previous dupacks."""
        raise NotImplementedError("dupack_over must be implemented by subclasses.")

    def consecutive_dupacks_received(self, packet: object | None = None) -> None:
        """Actions to be taken when three consecutive dupacks are received."""
        raise NotImplementedError("consecutive_dupacks_received must be implemented by subclasses.")

    def more_dupacks_received(self, packet: object | None = None) -> None:
        """Actions to be taken when more than three consecutive dupacks are received."""
        raise NotImplementedError("more_dupacks_received must be implemented by subclasses.")

    def cwnd_in_segments(self) -> float:
        """Return the congestion window expressed in number of MSS-sized segments."""
        return self.cwnd / self.mss

    def min_ssthresh(self) -> float:
        """The RFC 5681-compliant minimum slow-start threshold (2 MSS)."""
        return 2 * self.mss

    def set_before_control(self, current_time: float, packet_in_flight: float = 0) -> None:
        """Optional hook for controllers that need context before feedback."""
        _ = (current_time, packet_in_flight)

    def partial_ack_received(self, acknowledged_bytes: int, current_time: float) -> None:
        """Notify a partial recovery ACK without exiting or normal ACK growth.

        Such an ACK shows that another segment of the same window is missing. The transport
        retransmits the next missing range and retains its recovery frontier. Controllers may use
        newly acknowledged bytes to adjust the recovery window; this default leaves it unchanged.
        """
        _ = (acknowledged_bytes, current_time)


# What a timeout interrupts: a fast recovery, or the repair after an earlier timeout.
type Repair = Literal["fast_recovery", "timeout"]


def windows_after_timeout[W: (int, float)](
    repair: Repair | None,
    flight: float | Fraction,
    cwnd: W,
    ssthresh: W,
    one: W,
    prior: W,
    to_bytes: Callable[[W], float],
    cut: Callable[[Any], W],
) -> tuple[W, W]:
    """The new threshold at a timeout, and the window that CUBIC remembers from before it.

    A segment that is sent again can be lost too (RFC 5681 §4.3). The sender then waits at this
    segment while duplicate ACKs let new data go out, so the bytes in flight only seem to grow. What is
    in the network is at most a window, without what duplicate ACKs have added to it. The threshold is
    cut again from that, and it never rises.

    Windows can have any unit: `one` is a segment, `to_bytes` converts to bytes, and `cut` gives the
    threshold for a number of bytes in flight. `prior` is the window that CUBIC remembers now.
    """
    if repair is None:
        return cut(flight), cwnd
    if repair == "timeout" and cwnd == one:
        # No ACK has let the window grow since the last timeout, so it is the same segment again.
        # RFC 5681 §3.1 holds the threshold then.
        return ssthresh, prior
    window = ssthresh if repair == "fast_recovery" else cwnd
    return min(ssthresh, cut(min(flight, to_bytes(window)))), window


class LossBasedCongestionControl(CongestionControl):
    """Shared bookkeeping for Reno-like algorithms that respond to loss.

    This class handles slow start, fast recovery and timeouts. The derived classes must provide the
    congestion-avoidance rule via :meth:`_congestion_avoidance_ack` and may override the loss hooks
    if additional state (e.g., CUBIC's epoch) needs to be updated.

    The parameters are those of `CongestionControl`.
    """

    # The fraction of the bytes in flight that a loss takes away from the threshold, after three
    # duplicate ACKs and after a timeout. (CUBIC gives `beta` the opposite meaning, what is kept.)
    beta: float = 0.5
    beta_timeout: Final[float] = 0.5

    def __init__(
        self,
        mss: int = 512,
        cwnd: int = 512,
        ssthresh: int = 65535,
        debug: bool = False,
    ) -> None:
        super().__init__(mss, cwnd, ssthresh, debug)

        # Context is supplied before each transport feedback event: the bytes in flight, and the
        # time in seconds. None means a direct controller call without flight information; zero
        # is real.
        self.flight_size: float | None = None
        self.current_time: float = 0

        # Set by `retransmission_lost` until the timeout that follows.
        self._repair: Repair | None = None

        # Acknowledged bytes not yet spent on a window increase in congestion avoidance.
        self.ca_credit: float = 0

    def set_before_control(self, current_time: float, packet_in_flight: float = 0) -> None:
        """Record time in seconds and outstanding bytes before applying feedback."""
        self.current_time = current_time
        self.flight_size = packet_in_flight

    def retransmission_lost(self, in_fast_recovery: bool) -> None:
        """Remember what the timeout interrupts."""
        self._repair = "fast_recovery" if in_fast_recovery else "timeout"

    def ack_received_bytes(
        self, acknowledged_bytes: int, rtt: float | None, current_time: float
    ) -> None:
        """Use the transport's exact newly acknowledged byte count."""
        self.ack_received(rtt, current_time, acknowledged_bytes)

    def ack_received(
        self,
        rtt: float | None = 0,
        current_time: float = 0,
        acknowledged_bytes: int | None = None,
    ) -> None:
        """Grow on new ACKs; direct calls without a byte count acknowledge one MSS."""
        if acknowledged_bytes is None:
            acknowledged_bytes = self.mss

        # Consumed context must not leak into direct calls.
        self.flight_size = None

        # Below the threshold the window grows fast, at or above it slowly.
        if self.cwnd < self.ssthresh:
            self._slow_start_ack(acknowledged_bytes)
        else:
            self._congestion_avoidance_ack(rtt, current_time, acknowledged_bytes)

    def timer_expired(self, packet: object | None = None) -> None:
        """RFC 5681 timeout handling: lower the threshold and restart from one segment."""
        # The new threshold is based on the bytes in flight. Without that number, the window
        # stands in for it.
        prev_cwnd = self.cwnd
        flight = prev_cwnd if self.flight_size is None else self.flight_size
        self.ssthresh, _ = windows_after_timeout(
            self._repair,
            flight,
            prev_cwnd,
            self.ssthresh,
            self.mss,
            0,
            to_bytes=lambda window: window,
            cut=lambda size: self._ssthresh_after_loss(size, LossEvent.TIMEOUT),
        )
        self.flight_size = self._repair = None

        # Reset to one MSS per RFC 5681 §3.1, so slow start follows.
        self.cwnd = self.mss
        self.ca_credit = 0

        self._after_timeout(prev_cwnd, packet)

    def dupack_over(self) -> None:
        """Exit fast recovery once the lost data is cumulatively acknowledged."""
        # Drop the temporary extra window that recovery added.
        self.cwnd = self.ssthresh
        self.flight_size = None
        self.ca_credit = 0
        self._after_fast_recovery_exit()

    def partial_ack_received(self, acknowledged_bytes: int, current_time: float) -> None:
        """Keep one segment of NewReno headroom for the next missing range.

        NewReno is the variant of Reno that stays in fast recovery until everything that was in
        flight at the loss is acknowledged.
        """
        self.flight_size = None
        self.cwnd = self.ssthresh + self.mss

    def consecutive_dupacks_received(self, packet: object | None = None) -> None:
        """Standard fast retransmit / fast recovery entry."""
        # As for a timeout, the threshold follows the bytes in flight.
        prev_cwnd = self.cwnd
        flight = prev_cwnd if self.flight_size is None else self.flight_size
        self.flight_size = None
        self.ssthresh = self._ssthresh_after_loss(flight, LossEvent.FAST_LOSS)

        # Per RFC 5681 §3.2, inflate the window by 3 segments to keep the ACK clock. The three
        # duplicate ACKs show that three segments have left the network, so new ones may enter.
        self.cwnd = self.ssthresh + 3 * self.mss
        self.ca_credit = 0

        self._after_fast_loss(prev_cwnd, packet)

    def more_dupacks_received(self, packet: object | None = None) -> None:
        """Additional dupacks add one MSS so we clock out a replacement segment."""
        # Each one reports another segment that has arrived at the receiver.
        self.cwnd += self.mss
        self.flight_size = None
        self._during_fast_recovery(packet)

    def _slow_start_ack(self, acknowledged_bytes: int) -> None:
        """Grow by the acknowledged bytes, at most one MSS, and not past the threshold."""
        # RFC 5681 byte counting limits each ACK to one MSS. Days clamps the
        # threshold crossing rather than carrying its overshoot into avoidance.
        self.cwnd = min(self.ssthresh, self.cwnd + min(self.mss, acknowledged_bytes))

        # Congestion avoidance starts with no credit.
        if self.cwnd == self.ssthresh:
            self.ca_credit = 0

    @abstractmethod
    def _congestion_avoidance_ack(
        self,
        rtt: float | None,
        current_time: float,
        acknowledged_bytes: int,
    ) -> None:
        """Algorithm-specific congestion avoidance (one cwnd increase per RTT)."""

    def _ssthresh_after_loss(self, flight_size: float, event: LossEvent) -> float:
        """The new threshold in bytes: what is left of the flight after the cut, at least 2 MSS."""
        factor = self.beta_timeout if event == LossEvent.TIMEOUT else self.beta
        target = flight_size * (1 - factor)
        return max(self.min_ssthresh(), target)

    def _after_fast_loss(self, prev_cwnd: float, packet: object | None = None) -> None:
        """Hook for algorithms that maintain extra state on fast loss."""
        _ = (prev_cwnd, packet)

    def _during_fast_recovery(self, packet: object | None = None) -> None:
        """Hook invoked for each extra dupack while in fast recovery."""
        _ = packet

    def _after_fast_recovery_exit(self) -> None:
        """Hook invoked when fast recovery completes."""

    def _after_timeout(self, prev_cwnd: float, packet: object | None = None) -> None:
        """Hook invoked after the timeout logic resets cwnd."""
        _ = (prev_cwnd, packet)


class TCPReno(LossBasedCongestionControl):
    """Reno with byte-counted avoidance and transport-managed NewReno recovery.

    "Byte-counted" means that the window grows according to how many bytes are acknowledged, not
    how many ACKs arrive. "Transport-managed" means that the sender, not this class, decides when
    recovery begins and ends.

    With whole-number parameters the window stays in whole bytes: every step adds or subtracts
    whole bytes, and halving truncates.

    The parameters are those of `CongestionControl`.
    """

    def partial_ack_received(
        self,
        acknowledged_bytes: int,
        current_time: float,
    ) -> None:
        """Deflate by the advance, restoring one MSS for a full segment."""
        self.flight_size = None

        # Take the acknowledged bytes out of the window, as they are no longer in flight. If they
        # make up a segment or more, give one segment back for the retransmission.
        debit = acknowledged_bytes
        if debit >= self.mss:
            debit -= self.mss
        self.cwnd = max(self.mss, self.cwnd - debit)

    def _ssthresh_after_loss(self, flight_size: float, event: LossEvent) -> int:
        """Days halves outstanding bytes with integer truncation, to no less than 2 MSS."""
        return max(2 * self.mss, int(flight_size) // 2)

    def _congestion_avoidance_ack(
        self, rtt: float | None, current_time: float, acknowledged_bytes: int
    ) -> None:
        """Add one MSS for each current window's worth of newly ACKed bytes.

        A window's worth of bytes is acknowledged in about one round trip, so the window grows by
        about one segment per round trip.
        """
        # Reno needs neither the round-trip time nor the clock.
        del rtt, current_time
        self.ca_credit += acknowledged_bytes

        # Each increase raises the next window's cost. A cumulative ACK may
        # cover several windows; retain its unused byte credit for later ACKs.
        while self.ca_credit >= self.cwnd:
            self.ca_credit -= self.cwnd
            self.cwnd += self.mss
