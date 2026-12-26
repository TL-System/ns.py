"""Absolute events on SimPy's own queue, ordered by phase at each instant."""

from collections.abc import Callable
from heapq import heapify, heappush
from math import isfinite

import simpy
from simpy.events import NORMAL, EventPriority

ARRIVAL = NORMAL  # Includes ordinary user processes and packet deliveries.
TIMER = EventPriority(2)
SERVICE = EventPriority(3)


class ScheduledEvent(simpy.Event):
    """A successful event that can be yielded or cancelled before it runs."""

    def __init__(self, env: simpy.Environment, time: float, priority: int) -> None:
        if not isfinite(time) or time < env.now:
            raise ValueError("time must be finite and at or after env.now.")
        super().__init__(env)
        self.time = time
        self._ok = True
        self._value = None
        # env.schedule takes a delay. now + (time - now) can break exact ties.
        heappush(env._queue, (time, EventPriority(priority), next(env._eid), self))

    def cancel(self) -> None:
        """Remove this event so draining the queue won't advance to its time."""
        queue = self.env._queue
        for index, entry in enumerate(queue):
            if entry[3] is self:
                del queue[index]
                heapify(queue)
                return


def call_at[T](
    env: simpy.Environment,
    time: float,
    fn: Callable[[T], object],
    arg: T,
    priority: int = ARRIVAL,
) -> ScheduledEvent:
    """Call fn(arg) at an absolute time in seconds, even if time is now."""
    event = ScheduledEvent(env, time, priority)

    def invoke(_: simpy.Event) -> None:
        fn(arg)

    event.callbacks.append(invoke)
    return event


def processed(env: simpy.Environment) -> simpy.Event:
    """Return a reusable admission event that resumes a yielding process inline."""
    event = env.event()
    event._ok = True
    event._value = None
    # SimPy step() uses None for processed events but annotates only the live list.
    setattr(event, "callbacks", None)
    return event
