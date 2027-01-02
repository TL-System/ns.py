"""Whole nanoseconds in components, float seconds on SimPy's own queue.

This module decides when things happen in ns.py, and in which order.

SimPy keeps its clock, `env.now`, as a float in seconds. Floats round: 0.1 + 0.2
is not exactly 0.3. Two things that should happen at the same instant could then
differ in the last digit, and that digit would decide which runs first.
Components therefore do their time arithmetic in integers, counting
nanoseconds (ns), and turn a time into seconds only to put it on SimPy's queue.
One nanosecond count always gives the same float, so equal times stay equal.

Several events can fall into one nanosecond, and the result can depend on their
order. They run in three phases.

1. Arrival: packets are delivered to the next component.
2. Timer: retransmission and pacing timers expire. An acknowledgement that
   arrives exactly at the deadline is thus seen first, and cancels the timeout.
3. Service: an idle scheduler or network card picks the next packet to send. It
   picks only after it has seen everything that arrived in this nanosecond.

Within a phase, a key breaks the tie. See `Origin`.

SimPy's queue is a heap of (time, phase, key, event) entries, popped smallest
first. A SimPy process can only ask for `env.timeout(delay)`, which fixes
neither the exact float, nor the phase, nor the key. The events here are
therefore pushed onto the heap directly, and most of them just call a function,
which is also cheaper than running a process.
"""

from collections.abc import Callable
from functools import lru_cache
from heapq import heapify, heappush
from itertools import count
from math import ceil

import simpy
from simpy.events import NORMAL, EventPriority

# The three phases of a nanosecond. A smaller number runs first. `NORMAL` is the
# priority that SimPy gives to a timeout.
ARRIVAL = NORMAL  # Includes ordinary user processes and packet deliveries.
TIMER = EventPriority(2)
SERVICE = EventPriority(3)

NS_PER_SECOND = 1_000_000_000


def to_ns(time: float) -> int:
    """Round a time in seconds to the nearest whole nanosecond."""
    return round(time * NS_PER_SECOND)


def seconds(ns: int) -> float:
    """Convert to SimPy seconds. Nanoseconds round-trip for 26 simulated days.

    "Round-trip" means that `to_ns` gives back the very same integer.
    """
    return ns / NS_PER_SECOND


# A packet often crosses several links at the same bit rate. Keep a bounded
# set of recent size/rate pairs so random packet sizes cannot grow it forever.
@lru_cache(maxsize=2048)
def serialization_ns(size: float, rate: float) -> int:
    """Round each link transmission up as in Days' executor/src/time.rs.

    Serialization is the act of putting a packet onto a link bit by bit. It
    takes 8 * size / rate seconds, with `size` in bytes and `rate` in bits/s.
    The result is in nanoseconds, rounded up: the link is never free before the
    last bit has left. Days is a network simulator written in Rust, and rounds
    the same way.
    """
    if rate <= 0:
        raise ValueError("rate must be positive.")

    # Convert bytes to bits, keeping whole sizes and rates exact even for 1e9.
    if size.is_integer() and rate.is_integer():
        bits, bps = 8 * int(size), int(rate)

        # Divide integers, rounding up: no float is involved at all.
        return (bits * NS_PER_SECOND + bps - 1) // bps

    # A fractional size or rate has to go through floating point.
    return ceil(8 * size * NS_PER_SECOND / rate)


class Origin:
    """A host or egress port with its own event sequence (Days' EventKey).

    An egress port is the sending side of one link. Every event that a component
    schedules carries a key drawn from its origin. Among events of the same
    nanosecond and phase, the origin with the lower number goes first, and one
    origin's events go in the order their keys were drawn. The order thus comes
    from the network itself, not from which line of code happened to run first.
    Days orders its events by (time, phase, node, sequence number) in the same
    way.

    Give origins distinct nonnegative numbers or omit them for creation order.

    The outputs of a switch with adaptive routing are one process, as they choose
    together. Each then has an origin made by `output`, with the number of the
    switch and its own place in `slot`, and all of them draw from one sequence.
    """

    # Numbers for the origins that are created without one.
    _numbers = count()

    # Each output can have one transmission in progress. Sibling outputs
    # share the sequence but keep their own place for the wire's arrival.
    arrival_key: int | None = None

    def __init__(self, number: int | None = None) -> None:
        self.number = next(self._numbers) if number is None else number

        # A key is one integer: the origin's number above the low 64 bits, a
        # running count in them. Comparing keys compares the number first.
        # Leave the lowest range to SimPy's own events, which run first.
        self._keys = count((self.number + 1) << 64)

        # The place among the outputs of one process.
        self.slot = 0

    def output(self, slot: int) -> Origin:
        """Return the origin of one output of this process."""
        origin = Origin(self.number)
        origin._keys, origin.slot = self._keys, slot
        return origin

    def draw(self) -> int:
        """Reserve the next key at event creation, even for a deferred push.

        A timer may put its event on the queue later than it was armed. The key
        drawn at arming keeps the place that the event would have had.
        """
        return next(self._keys)


class ScheduledEvent(simpy.Event):
    """A successful event that can be yielded or cancelled before it runs.

    It is placed on SimPy's queue at an absolute time in nanoseconds, in a given
    phase. A process can `yield` it like any other SimPy event.
    """

    __slots__ = ("_priority", "callbacks", "env", "time_ns")

    # The outcome is known from the start: success, with no value. The queue
    # only decides when the callbacks run.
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
        """Put this event on SimPy's queue, at `time_ns` in phase `priority`."""
        env = self.env
        if not isinstance(time_ns, int):
            raise ValueError("time must be whole nanoseconds.")

        # Refuse the past. A process that waited with `env.timeout` adds floats,
        # so the clock can be a tiny bit later than the float of the current
        # nanosecond. That still counts as now, and time must not move back.
        time = seconds(time_ns)
        if time < env.now:
            if time_ns != to_ns(env.now):
                raise ValueError("time must be at or after env.now.")
            time = env.now  # A user process may be just past the grid point.

        self.time_ns = time_ns
        self._priority = EventPriority(priority)

        # Without an origin's key, take SimPy's own running number.
        if key is None:
            key = next(env._eid)

        # Push the entry ourselves, because `env.schedule` takes a delay, and
        # now + (time - now) can differ from `time` and so break exact ties.
        heappush(env._queue, (time, self._priority, key, self))

    def reschedule(self, time_ns: int, key: int | None) -> None:
        """Move a pending deadline or renew its key without waking its process."""
        self.cancel()
        self._push(time_ns, self._priority, key)

    def cancel(self) -> None:
        """Remove this event so draining the queue won't advance to its time.

        It does nothing if the event is no longer queued.
        """
        # Find the entry, take it out, and restore the heap order.
        queue = self.env._queue
        for index, entry in enumerate(queue):
            if entry[3] is self:
                del queue[index]
                heapify(queue)
                return


class _Call[T](ScheduledEvent):
    """Store the function and argument directly instead of closing over them.

    A packet simulation creates one such event for almost every step a packet
    takes, so it should be cheap to create.
    """

    __slots__ = ("arg", "fn")

    def __init__(
        self,
        env: simpy.Environment,
        fn: Callable[[T], object],
        arg: T,
    ) -> None:
        # This skips the parent's constructor: `call_at` does the pushing.
        self.env = env
        self.fn = fn
        self.arg = arg

        # SimPy passes the event itself, so all calls share one unbound method.
        # Keep the list writable for processes that yield this call.
        self.callbacks = [_Call.invoke]

    def invoke(self) -> None:
        """Call the function, once, when SimPy processes this event."""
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
    """Call fn(arg) at an absolute nanosecond, optionally with a drawn key.

    `priority` is the phase: ARRIVAL, TIMER or SERVICE. `key` comes from
    `Origin.draw`. The returned event can be cancelled or yielded.
    """
    event = _Call(env, fn, arg)
    event._push(time_ns, priority, key)
    return event


def processed(env: simpy.Environment) -> simpy.Event:
    """Return a reusable admission event that resumes a yielding process inline.

    A component returns it from `put` when it accepts a packet. A process may
    `yield` it and continues at once, without a trip through SimPy's queue.
    """
    # Make the event look successful.
    event = env.event()
    event._ok = True
    event._value = None

    # SimPy step() uses None for processed events but annotates only the live list.
    setattr(event, "callbacks", None)

    return event
