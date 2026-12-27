"""A restartable, one-shot callback timer using simulation seconds."""

import math
from collections.abc import Callable, Generator

import simpy

from ns.utils.schedule import TIMER, Origin, ScheduledEvent, seconds, to_ns


class Timer:
    """Call timeout_callback(timer_id) once after rto seconds, after arrivals.

    The callback may call restart() to rearm the timer. Each arm reserves the
    host origin's next key, as in Days' scalar TCP sender. The process can
    defer scheduling a later deadline without changing its order at ties.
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
        self._arm(rto, None)
        self._pending: ScheduledEvent | None = None
        self.action = env.process(self.run())

    @property
    def timer_expiry(self) -> float:
        """The absolute deadline in seconds."""
        return seconds(self._deadline_ns)

    def _arm(self, rto: float, start_time: float | None) -> None:
        if not math.isfinite(rto) or rto < 0:
            raise ValueError("rto must be finite and nonnegative.")
        if start_time is not None and not math.isfinite(start_time):
            raise ValueError("start_time must be finite.")
        self.rto = rto
        self.timer_started = self.env.now if start_time is None else start_time
        self._deadline_ns = to_ns(self.timer_started) + to_ns(rto)
        # Days assigns a new key on every arm, even for the same deadline.
        self._key = self.origin.draw() if self.origin is not None else None
        self.stopped = False

    def run(self) -> Generator[simpy.Event, None, None]:
        """Check the current deadline after arrivals, before service selection."""
        while not self.stopped:
            if self._pending is None or self._pending.processed:
                when = max(to_ns(self.env.now), self._deadline_ns)
                self._pending = ScheduledEvent(self.env, when, TIMER, self._key)
            try:
                yield self._pending
            except simpy.Interrupt:
                continue

            if to_ns(self.env.now) < self._deadline_ns:
                # Later restarts share the original wakeup until it runs.
                continue

            # Disarm before invoking the callback. Only an explicit restart
            # rearms it, so a one-shot callback cannot loop at the same time.
            self.stopped = True
            self.timeout_callback(self.timer_id)

    def stop(self) -> None:
        """Interrupt the waiting process but leave its wakeup queued for reuse."""
        self.stopped = True
        self._deadline_ns = to_ns(self.env.now)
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
        """Rearm relative to now, or to an explicit start time in seconds."""
        self._arm(revised_rto, start_time)
        if not self.action.is_alive:
            self.action = self.env.process(self.run())
        pending = self._pending
        if pending is not None and not pending.processed:
            if self._deadline_ns <= pending.time_ns:
                when = max(to_ns(self.env.now), self._deadline_ns)
                pending.reschedule(when, self._key)
