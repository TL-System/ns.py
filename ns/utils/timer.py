"""A restartable, one-shot callback timer using simulation seconds."""

import math
from collections.abc import Callable, Generator

import simpy

from ns.utils.schedule import TIMER, ScheduledEvent


class Timer:
    """A simple timer that expires after a timeout value. When it expires, it runs a
    provided callback function.

    Parameters
    ----------
    env: simpy.Environment
        The simulation environment.
    timer_id: int
        The id of this timer, used as a parameter when the timeout
        callback function is called.
    timeout_callback:
        The callback function that runs when the timer expires.
    rto: float
        A finite, nonnegative timeout in seconds. A callback may call ``restart()``
        to rearm this timer; otherwise expiration ends the process.
    """

    def __init__(
        self,
        env: simpy.Environment,
        timer_id: int,
        timeout_callback: Callable[[int], None],
        rto: float,
    ) -> None:
        if not math.isfinite(rto) or rto < 0:
            raise ValueError("rto must be finite and nonnegative.")
        self.env = env
        self.timer_id = timer_id
        self.timeout_callback = timeout_callback
        self.rto = rto
        self.timer_started = self.env.now
        self.timer_expiry = self.timer_started + rto
        self.stopped = False
        self._pending: ScheduledEvent | None = None
        self.action = env.process(self.run())

    def run(self) -> Generator[simpy.Event, None, None]:
        """Check the current deadline after arrivals, before service selection."""
        while not self.stopped:
            # Even an elapsed deadline waits for the timer phase at this instant.
            when = max(self.env.now, self.timer_expiry)
            self._pending = ScheduledEvent(self.env, when, TIMER)
            try:
                yield self._pending
            except simpy.Interrupt:
                if self._pending is not None:  # Direct interrupt of timer.action.
                    self._pending.cancel()
                continue

            self._pending = None
            if self.env.now < self.timer_expiry:
                # Later restarts share the original wakeup until it runs.
                continue

            # Disarm before invoking the callback. Only an explicit restart
            # rearms it, so a one-shot callback cannot loop at the same time.
            self.stopped = True
            self.timeout_callback(self.timer_id)

    def _cancel_wait(self) -> None:
        """Wake a waiting process once, even across several synchronous restarts."""
        if self._pending is not None:
            self._pending.cancel()
            self._pending = None
            self.action.interrupt()

    def stop(self) -> None:
        """Cancel the callback and wake a waiting process so it can finish."""
        self.stopped = True
        self.timer_expiry = self.env.now
        self._cancel_wait()

    def restart(self, revised_rto: float, start_time: float | None = None) -> None:
        """Rearm relative to now, or to an explicit start time in seconds."""
        if not math.isfinite(revised_rto) or revised_rto < 0:
            raise ValueError("rto must be finite and nonnegative.")
        if start_time is not None and not math.isfinite(start_time):
            raise ValueError("start_time must be finite.")
        self.rto = revised_rto
        # None means omitted; zero is a valid original transmission timestamp.
        self.timer_started = self.env.now if start_time is None else start_time
        self.timer_expiry = self.timer_started + revised_rto
        self.stopped = False
        if not self.action.is_alive:
            self.action = self.env.process(self.run())
        elif self._pending is not None and self.timer_expiry < self._pending.time:
            self._cancel_wait()
