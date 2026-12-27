"""
Implemented variants of a packet splitter element, which sends a copy of
the arriving packets to each downstream element.

The first branch gets the original packet, and every other branch a copy, so
that what one path writes into its packet does not show on another.
"""

import copy
from typing import Any

from ns.packet.packet import Packet


def _copy_packet(packet: Packet) -> Packet:
    """Copy path-owned metadata while keeping opaque application payload shared."""
    # A shallow copy shares every object that the packet refers to.
    duplicate = copy.copy(packet)

    # These two are changed along the way, so each copy needs its own.
    duplicate.prio = copy.deepcopy(packet.prio)
    duplicate.perhop_time = copy.deepcopy(packet.perhop_time)
    return duplicate


class Splitter:
    """A simple two-way splitter with two downstream elements."""

    def __init__(self) -> None:
        # Connect these to the two downstream elements.
        self.out1: Any = None
        self.out2: Any = None

    def put(self, packet: Packet) -> Any:
        """Sends a packet to this element.

        Returns what `out1` returns, because it gets the original packet: None
        if it drops the packet or is not connected.
        """
        # Snapshot before calling any downstream put(): it can synchronously
        # update priorities, per-hop times, or other scalar packet attributes.
        duplicate = _copy_packet(packet) if self.out2 is not None else None

        result = self.out1.put(packet) if self.out1 is not None else None

        if self.out2 is not None:
            self.out2.put(duplicate)

        return result


class NWaySplitter:
    """An N-way splitter with *N* downstream elements.

    N is an integer larger than 1. Connect the elements through `outs`, a list
    of N places.
    """

    def __init__(self, N: int) -> None:
        if isinstance(N, int):
            if N > 1:
                self.outs: list[Any] = [None] * N
                self.N = N
            else:
                raise ValueError("N should be larger than 1.")
        else:
            raise TypeError("N should be an integer larger than 1.")

    def put(self, packet: Packet) -> Any:
        """Sends a packet to this element.

        Returns what the first branch returns, because it gets the original
        packet: None if it drops the packet or is not connected.
        """
        # Every branch starts with the arrival's metadata, even if the first
        # branch mutates its packet inside put(). Disconnected branches are unused.
        packets = [packet] + [_copy_packet(packet) for _ in range(self.N - 1)]

        results = [
            out.put(branch_packet) if out is not None else None
            for out, branch_packet in zip(self.outs, packets)
        ]

        return results[0]
