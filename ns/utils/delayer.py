"""FIFO packet delays in simulation seconds, preserving packet ownership.

Two elements that hold packets for a while and pass them on in the order they
came ("FIFO" means first in, first out). `Delayer` adds a random delay, like
jitter in a network. `StackDelayer` models the time a computer needs to process
packets one after another.

"Preserving packet ownership" means that the very same `Packet` object comes
out, not a copy.
"""

from collections.abc import Generator
from math import isfinite
from random import uniform
from typing import Any

import simpy

from ns.packet.packet import Packet


class Delayer:
    """Add a uniform delay without allowing later packets to overtake earlier ones.

    Each packet draws its own delay, uniformly between 0 and max_delay. A packet
    stuck behind one with a longer delay leaves right after it.

    Parameters
    ----------
    env: simpy.Environment
        The simulation environment.
    max_delay: float
        The maximum added delay in seconds, finite and nonnegative.
    """

    def __init__(self, env: simpy.Environment, max_delay: float) -> None:
        if not isfinite(max_delay) or max_delay < 0:
            raise ValueError("max_delay must be finite and nonnegative.")

        self.env = env
        self.max_delay = max_delay

        # Waiting (packet, departure time in seconds) pairs.
        self.queue = simpy.Store(env)

        # Preserve the inspection attribute; Store owns the waiting entries and
        # wakes the process directly, without accumulating separate wake tokens.
        self.waiting_queue = self.queue.items

        # The next component, and the process that forwards to it.
        self.out: Any = None
        self.action = env.process(self.run())

    def run(self) -> Generator[simpy.Event, Any]:
        """Wait for a packet, then for its arrival-based deadline if still ahead."""
        while True:
            packet, scheduled_time = yield self.queue.get()

            # If an earlier packet held up this one, its own deadline may have
            # passed. Deliver now to preserve FIFO without adding another delay.
            if self.env.now < scheduled_time:
                yield self.env.timeout(scheduled_time - self.env.now)

            self.out.put(packet)

    def put(self, packet: Packet) -> simpy.Event:
        """Queue the original packet with its independently sampled deadline.

        Returns an event of the internal store. Every packet is accepted.
        """
        delay_time = uniform(0, self.max_delay)
        return self.queue.put((packet, self.env.now + delay_time))


class StackDelayer:
    """Model sequential stack processing at a byte rate, preserving FIFO order.

    The "stack" is the software that handles a packet in a computer, such as its
    network protocol stack. It works on one packet at a time, so a packet first
    waits for those ahead of it.

    Parameters
    ----------
    env: simpy.Environment
        The simulation environment.
    speed: float
        Processing speed in bytes/second, positive; infinity adds no delay.
    """

    def __init__(self, env: simpy.Environment, speed: float) -> None:
        if not speed > 0:
            raise ValueError("speed must be positive.")

        self.env = env
        self.speed = speed

        # Packets not yet being processed.
        self.queue = simpy.Store(env)
        self.waiting_queue = self.queue.items

        # The next component, and the process that forwards to it.
        self.out: Any = None
        self.action = env.process(self.run())

    def run(self) -> Generator[simpy.Event, Any]:
        """Wait for each packet, then serialize its stack processing in seconds."""
        while True:
            packet = yield self.queue.get()

            # Both size and speed use bytes, unlike a link rate in bits/second;
            # there is no factor of eight for this processing delay.
            yield self.env.timeout(packet.size / self.speed)

            self.out.put(packet)

    def put(self, packet: Packet) -> simpy.Event:
        """Queue the original packet for sequential processing.

        Returns an event of the internal store. Every packet is accepted.
        """
        return self.queue.put(packet)
