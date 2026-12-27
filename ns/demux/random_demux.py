"""A demultiplexing element that chooses the output port at random.

A demultiplexer has one input and several outputs, and picks an output for each
packet. This one ignores what is in the packet and has no forwarding table. It
draws an output for every packet on its own, so packets of one flow can take
different outputs.

Picking an output takes no simulated time.
"""

from collections.abc import Sequence
from math import isfinite
from random import choices
from typing import Any

import simpy

from ns.packet.packet import Packet


class RandomDemux:
    """Send each packet to an output drawn according to the given weights.

    The constructor takes a list of probabilities, one for each output port. Set
    the entries of ``outs`` to connect the output ports to other network
    elements. A packet that draws an unconnected port is dropped; there is no
    default output.

    The draws use Python's global random generator, so call ``random.seed`` for
    a run that can be repeated.

    Parameters
    ----------
    env : simpy.Environment
        the simulation environment
    probs : List
        nonnegative, finite relative probability weights for the output ports;
        at least one weight must be positive. They need not sum to one.
    """

    def __init__(self, env: simpy.Environment, probs: Sequence[float]) -> None:
        self.env = env

        # A copy, so that the caller cannot change the weights later.
        self.probs = list(probs)

        # The weights must make sense as relative chances.
        if (
            not self.probs
            or any(not isfinite(weight) or weight < 0 for weight in self.probs)
            or not isfinite(sum(self.probs))
            or sum(self.probs) <= 0
        ):
            raise ValueError(
                "Probability weights must be finite, nonnegative, and have a positive total."
            )

        # One output per weight, not yet connected.
        self.n_ports = len(self.probs)
        self.outs: list[Any] = [None for __ in range(self.n_ports)]

        # Every arrival counts as received, including the dropped ones.
        self.packets_received = 0
        self.packets_dropped = 0

    def put(self, packet: Packet) -> Any:
        """Forward a packet, returning what the chosen output's `put` returns.

        Returns None if the chosen output is not connected, which counts as a
        drop.
        """

        self.packets_received += 1

        # `choices` returns a list, here of one output.
        out = choices(self.outs, weights=self.probs)[0]

        # A disconnected selected branch drops, rather than changing the draw
        # by retrying until a connected branch happens to win.
        if out is None:
            self.packets_dropped += 1
            return None

        return out.put(packet)
