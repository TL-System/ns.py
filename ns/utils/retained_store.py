"""Release packet ownership after a downstream scheduler has reordered service."""

from typing import Any

import simpy

from ns.packet.packet import Packet
from ns.utils.taggedstore import TaggedStore


class RetainedStore:
    """Hold packets during downstream service without scheduling SimPy events."""

    def __init__(self) -> None:
        self.items: list[Packet] = []

    def put(self, packet: Packet) -> None:
        """Keep a packet in admission order until downstream releases it."""
        self.items.append(packet)

    def get(self, packet: Packet | None = None) -> Packet:
        """Release the requested object, or the oldest packet by default."""
        for index, item in enumerate(self.items):
            if packet is None or item is packet:
                return self.items.pop(index)
        raise ValueError("No matching packet is retained.")


def remove_packet(store: Any, packet: Packet) -> simpy.Event | Packet:
    """Remove the exact retained packet while preserving pending-put wakeups.

    Ownership stores do not have pending service gets: a separate downstream
    queue drives local selection. Downstream order may differ from the retained
    FIFO or heap, so an unconditional get would release a different packet.
    Minimal adapters exposing only get() retain that existing callback API.
    """
    if isinstance(store, (RetainedStore, TaggedStore)):
        return store.get(packet)
    if hasattr(store, "items"):
        index = next(i for i, item in enumerate(store.items) if item is packet)
        # Move only the selected object, leaving all remaining FIFO order intact.
        # A real Store.get() schedules the usual SimPy capacity wakeup callbacks.
        store.items.insert(0, store.items.pop(index))
    return store.get()
