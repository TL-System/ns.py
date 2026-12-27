"""Whole nanoseconds in components, float seconds on SimPy's own queue."""

from collections.abc import Callable
from heapq import heapify, heappush
from itertools import count
from math import ceil

import simpy
from simpy.events import NORMAL, EventPriority

ARRIVAL = NORMAL  # Includes ordinary user processes and packet deliveries.
TIMER = EventPriority(2)
SERVICE = EventPriority(3)
NS_PER_SECOND = 1_000_000_000


def to_ns(seconds: float) -> int:
    """Round seconds to the nearest whole nanosecond."""
    return round(seconds * NS_PER_SECOND)


def seconds(ns: int) -> float:
    """Convert to SimPy seconds. Nanoseconds round-trip for 26 simulated days."""
    return ns / NS_PER_SECOND


def serialization_ns(size: float, rate: float) -> int:
    """Round each link transmission up as in Days' executor/src/time.rs."""
    if rate <= 0:
        raise ValueError("rate must be positive.")
    # Convert bytes to bits, keeping whole sizes and rates exact even for 1e9.
    if size.is_integer() and rate.is_integer():
        bits, bps = 8 * int(size), int(rate)
        return (bits * NS_PER_SECOND + bps - 1) // bps
    return ceil(8 * size * NS_PER_SECOND / rate)


class Origin:
    """A host or egress port with its own event sequence (Days' EventKey).

    Give origins distinct nonnegative numbers or omit them for creation order.
    """

    _numbers = count()

    def __init__(self, number: int | None = None) -> None:
        self.number = next(self._numbers) if number is None else number
        # Leave the lowest range to SimPy's own events, which run first.
        self._keys = count((self.number + 1) << 64)

    def draw(self) -> int:
        """Reserve the next key at event creation, even for a deferred push."""
        return next(self._keys)


class ScheduledEvent(simpy.Event):
    """A successful event that can be yielded or cancelled before it runs."""

    __slots__ = ("_priority", "callbacks", "env", "time_ns")
    _ok = True
    _value = None

    def __init__(
        self,
        env: simpy.Environment,
        time_ns: int,
        priority: int,
        key: int | None = None,
    ) -> None:
        super().__init__(env)
        self._push(time_ns, priority, key)

    def _push(self, time_ns: int, priority: int, key: int | None) -> None:
        env = self.env
        if not isinstance(time_ns, int):
            raise ValueError("time must be whole nanoseconds.")
        time = seconds(time_ns)
        if time < env.now:
            if time_ns != to_ns(env.now):
                raise ValueError("time must be at or after env.now.")
            time = env.now  # A user process may be just past the grid point.
        self.time_ns = time_ns
        self._priority = EventPriority(priority)
        if key is None:
            key = next(env._eid)
        # env.schedule takes a delay. now + (time - now) can break exact ties.
        heappush(env._queue, (time, self._priority, key, self))

    def reschedule(self, time_ns: int, key: int | None) -> None:
        """Move a pending deadline or renew its key without waking its process."""
        self.cancel()
        self._push(time_ns, self._priority, key)

    def cancel(self) -> None:
        """Remove this event so draining the queue won't advance to its time."""
        queue = self.env._queue
        for index, entry in enumerate(queue):
            if entry[3] is self:
                del queue[index]
                heapify(queue)
                return


class _Call[T](ScheduledEvent):
    """Store the function and argument directly instead of closing over them."""

    __slots__ = ("arg", "fn")

    def __init__(
        self,
        env: simpy.Environment,
        fn: Callable[[T], object],
        arg: T,
    ) -> None:
        self.env = env
        self.fn = fn
        self.arg = arg
        # SimPy passes the event itself, so all calls share one unbound method.
        # Keep the list writable for processes that yield this call.
        self.callbacks = [_Call.invoke]

    def invoke(self) -> None:
        # A retained event handle should not keep a packet or receiver alive.
        fn, arg = self.fn, self.arg
        del self.fn, self.arg
        fn(arg)


def call_at[T](
    env: simpy.Environment,
    time_ns: int,
    fn: Callable[[T], object],
    arg: T,
    priority: int = ARRIVAL,
    key: int | None = None,
) -> ScheduledEvent:
    """Call fn(arg) at an absolute nanosecond, optionally with a drawn key."""
    event = _Call(env, fn, arg)
    event._push(time_ns, priority, key)
    return event


def processed(env: simpy.Environment) -> simpy.Event:
    """Return a reusable admission event that resumes a yielding process inline."""
    event = env.event()
    event._ok = True
    event._value = None
    # SimPy step() uses None for processed events but annotates only the live list.
    setattr(event, "callbacks", None)
    return event
