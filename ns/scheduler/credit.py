"""Hop-by-hop credit flow control as in Days' scalar/credit.rs.

A packet that arrives at a full queue is lost. Credits prevent this: a sender
may only send as much as the receiver at the other end of the link has promised
to have room for. "Hop-by-hop" means that each link does this for itself.

The room is counted in units of `unit_bytes`. The sender starts with a pool of
`initial_credits` units. It spends some when it starts to send a packet. The
receiver gives them back once the packet starts its own transmission there, and
so no longer waits in the receiving queue. A sender without enough units waits.

    sender                  link                  receiving queue
    spend units  ---------- packet ----------->   holds the packet
    refund       <--------- credits -----------   packet starts service

With units of 512 bytes, a packet of 1000 bytes takes two. Days is the author's
simulator, written in Rust.
"""

from dataclasses import dataclass
from math import ceil
from typing import Any

from ns.packet.packet import Packet
from ns.utils.schedule import Origin, call_at, serialization_ns, to_ns


class Credit:
    """Set the receive space reserved for one outgoing link into a switch.

    Each transmitter has its own pool even when the settings are shared.
    All priorities spend from it at the start of service. The receiving
    scheduler sends returns after 64 bytes of serialization on the reverse
    link and reverse_delay seconds of propagation.

    Parameters
    ----------
    initial_credits: int
        size of the pool, in units.
    unit_bytes: int
        bytes of receive space that one unit stands for.
    coalesce_units: int
        freed units are collected until there are this many, to send fewer
        returns. Defaults to 1.
    reverse_delay: float
        propagation delay of a return, in seconds. Defaults to 0.
    """

    def __init__(
        self,
        initial_credits: int,
        unit_bytes: int,
        coalesce_units: int = 1,
        reverse_delay: float = 0,
    ) -> None:
        for value in (initial_credits, unit_bytes, coalesce_units):
            if not isinstance(value, int) or value < 1:
                raise ValueError("Credits and unit sizes must be positive integers.")

        # A larger batch could never fill up.
        if coalesce_units > initial_credits:
            raise ValueError("coalesce_units cannot exceed initial_credits.")
        if reverse_delay < 0:
            raise ValueError("reverse_delay must be nonnegative.")

        # The pool in units, the unit in bytes, the batch in units.
        self.initial_credits = initial_credits
        self.unit_bytes = unit_bytes
        self.coalesce_units = coalesce_units

        # Kept in whole nanoseconds, like all event times.
        self.reverse_delay_ns = to_ns(reverse_delay)

    def units(self, size: float) -> int:
        """Reserve whole units, including a partly filled last unit."""

        # Whole sizes are rounded up with integers, without floating point.
        if size.is_integer():
            return (int(size) + self.unit_bytes - 1) // self.unit_bytes
        return ceil(size / self.unit_bytes)

    def refund(self, available: int, units: int) -> int:
        """Apply one return without exceeding the original pool."""
        if units <= 0 or available + units > self.initial_credits:
            raise ValueError("Invalid link credit return.")
        return available + units


def refuse_loss(packet: Packet) -> None:
    """Stop a run that would otherwise just run out of credits and end early."""
    if getattr(getattr(packet, "upstream", None), "credit", None) is not None:
        raise ValueError(
            "A link with credits lost a packet, and its credits can never return. "
            "Use a wire without loss and give the receiver room for all credits."
        )


@dataclass
class CreditReturn:
    """Units still waiting or ready to return on one input to one queue.

    `upstream` is the sender at the other end of the input link. `waiting` counts
    the units of its packets in this queue, and `pending` the units that are
    free again but not yet sent back.
    """

    upstream: Any
    credit: Credit
    waiting: int = 0
    pending: int = 0

    def release(self, size: float, now: int, origin: Origin) -> None:
        """Free space at service start. Flush a partial batch on drain."""

        # Move the packet's units from "waiting" to "to be returned".
        units = self.credit.units(size)
        self.waiting -= units
        self.pending += units

        # Send a full batch, or what there is when no packet of this input is
        # left: otherwise the last units might never reach the sender.
        if self.pending and (self.pending >= self.credit.coalesce_units or self.waiting == 0):
            # A return is 64 bytes at the link's bit rate, outside its queue.
            delay = self.credit.reverse_delay_ns + serialization_ns(64, self.upstream.rate)
            call_at(
                self.upstream.env,
                now + delay,
                self.upstream.refund,
                self.pending,
                key=origin.draw(),
            )
            self.pending = 0
