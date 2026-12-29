"""A restartable, one-shot callback timer using simulation seconds.

A TCP or RoCE sender restarts its retransmission timer on almost every
acknowledgement, and the timer rarely expires. Removing and adding an event in
SimPy's queue each time would be wasteful. So a restart that moves the deadline
later only writes the new deadline down. The event that is already queued stays
where it is. When it fires, the timer sees that the deadline has not come yet,
and schedules one more event for the rest of the wait. Only a restart that
moves the deadline to the queued time or earlier touches the queue at once.
"""

import math
from collections.abc import Callable, Generator

import simpy

from ns.utils.schedule import TIMER, Origin, ScheduledEvent, seconds, to_ns


class Timer:
    """Call timeout_callback(timer_id) once after rto seconds, after arrivals.

    "After arrivals" means in the timer phase: packets delivered in the same
    nanosecond are handled first, and may still stop or restart the timer.

    The callback may call restart() to rearm the timer. Each arm reserves the
    host origin's next key, as in Days' scalar TCP sender. The process can
    defer scheduling a later deadline without changing its order at ties.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    timer_id: int
        passed to the callback, to tell what expired.
    timeout_callback: function
        called with timer_id when the timer expires.
    rto: float
        the timeout in seconds, finite and nonnegative. The name stands for
        retransmission timeout.
    origin: Origin or None
        orders this expiry among events of the same nanosecond. Defaults to
        None, which takes SimPy's own numbering.
    """

    def __init__(
        self,
        env: simpy.Environment,
        timer_id: int,
        timeout_callback: Callable[[int], None],
        rto: float,
        origin: Origin | None = None,
    ) -> None:
        self.env = env
        self.timer_id = timer_id
        self.timeout_callback = timeout_callback
        self.origin = origin

        # Set the first deadline, counting from now.
        self._arm(rto, None)

        # The one queued wakeup, if any, and the process that waits for it.
        self._pending: ScheduledEvent | None = None
        self.action = env.process(self.run())

    @property
    def timer_expiry(self) -> float:
        """The absolute deadline in seconds."""
        return seconds(self._deadline_ns)

    def _arm(self, rto: float, start_time: float | None) -> None:
        """Set the deadline to `rto` seconds after `start_time`, or after now."""
        # Check everything first, so a bad call leaves the timer as it was.
        if not math.isfinite(rto) or rto < 0:
            raise ValueError("rto must be finite and nonnegative.")
        if start_time is not None and not math.isfinite(start_time):
            raise ValueError("start_time must be finite.")

        # The deadline is kept in nanoseconds: each part is rounded, then added.
        self.rto = rto
        self.timer_started = self.env.now if start_time is None else start_time
        self._deadline_ns = to_ns(self.timer_started) + to_ns(rto)

        # Days assigns a new key on every arm, even for the same deadline.
        self._key = self.origin.draw() if self.origin is not None else None
        self.stopped = False

    def run(self) -> Generator[simpy.Event]:
        """Check the current deadline after arrivals, before service selection.

        The process waits for the queued wakeup, and ends when the timer has
        expired or has been stopped.
        """
        while not self.stopped:
            # Queue a wakeup only if none is waiting. A deadline that has
            # already passed is due now.
            if self._pending is None or self._pending.processed:
                when = max(to_ns(self.env.now), self._deadline_ns)
                self._pending = ScheduledEvent(self.env, when, TIMER, self._key)

            # `stop` interrupts this wait. Go back to look at the flag.
            wakeup = self._pending
            try:
                yield wakeup
            except simpy.Interrupt:
                continue

            # Compare the scheduled nanoseconds. After a long backoff the
            # float clock can round down and make a due wakeup look early.
            if wakeup.time_ns < self._deadline_ns:
                # Later restarts share the original wakeup until it runs.
                continue

            # Disarm before invoking the callback. Only an explicit restart
            # rearms it, so a one-shot callback cannot loop at the same time.
            self.stopped = True
            self.timeout_callback(self.timer_id)

    def stop(self) -> None:
        """Interrupt the waiting process but leave its wakeup queued for reuse.

        A later restart can use that event again. If none comes, the event fires
        with nobody waiting, and still moves the clock to its time.
        """
        self.stopped = True
        self._deadline_ns = to_ns(self.env.now)

        # There is something to interrupt only while the process waits.
        pending = self._pending
        if pending is not None and not pending.processed and self.action.is_alive:
            self.action.interrupt()

    def cancel(self) -> None:
        """Stop and remove the wakeup when no further deadline is expected."""
        self.stop()

        if self._pending is not None and not self._pending.processed:
            self._pending.cancel()
            self._pending = None

    def restart(self, revised_rto: float, start_time: float | None = None) -> None:
        """Rearm relative to now, or to an explicit start time in seconds.

        `revised_rto` is the new timeout in seconds.
        """
        self._arm(revised_rto, start_time)

        # The process has ended if the timer had expired or stopped. Start anew.
        if not self.action.is_alive:
            self.action = self.env.process(self.run())

        # A queued wakeup that comes too late, or right at the new deadline,
        # must move, and takes the new key. An earlier one can stay: see `run`.
        pending = self._pending
        if pending is not None and not pending.processed:
            if self._deadline_ns <= pending.time_ns:
                when = max(to_ns(self.env.now), self._deadline_ns)
                pending.reschedule(when, self._key)
