"""Release packet ownership after a downstream scheduler has reordered service.

Several stages, such as two schedulers in a row, can share one buffer. The first
stage then keeps each packet on its books, although a later stage is serving it,
until the last stage releases it. The later stage may send packets in another
order than they came, so it must release one particular packet, not simply the
oldest. `RetainedStore` is a list that supports this. A port and its
`PortStats` use it, and so does each class of a scheduler.
"""

from typing import Any

import simpy

from ns.packet.packet import Packet
from ns.utils.taggedstore import TaggedStore

# What a scheduler or shaper says if it is given packets of an earlier stage's
# buffer, but was not told to release them.
FORGOTTEN_FLAG = (
    "The stage before this one has zero_downstream_buffer=True, so give this one zero_buffer=True."
)


class RetainedStore:
    """Hold packets during downstream service without scheduling SimPy events.

    Unlike a `simpy.Store`, `put` and `get` act at once and return no event.
    """

    def __init__(self) -> None:
        # The packets held, oldest first.
        self.items: list[Packet] = []

    def put(self, packet: Packet) -> None:
        """Keep a packet in admission order until downstream releases it."""
        self.items.append(packet)

    def get(self, packet: Packet | None = None) -> Packet:
        """Release the requested object, or the oldest packet by default."""
        # Match the object itself (`is`), not merely an equal one.
        for index, item in enumerate(self.items):
            if packet is None or item is packet:
                return self.items.pop(index)

        raise ValueError("No matching packet is retained.")


def remove_packet(store: Any, packet: Packet) -> simpy.Event | Packet:
    """Remove the exact retained packet while preserving pending-put wakeups.

    A stage that releases a packet calls this with the `upstream_store` it was
    given. A `RetainedStore` or `TaggedStore` can remove a chosen object itself.
    Other stores can only hand out their first item.

    Ownership stores do not have pending service gets: a separate downstream
    queue drives local selection. Downstream order may differ from the retained
    FIFO or heap, so an unconditional get would release a different packet.
    Minimal adapters exposing only get() retain that existing callback API.

    The result is the packet, except that a SimPy store returns its get event.
    """
    if isinstance(store, (RetainedStore, TaggedStore)):
        return store.get(packet)

    # A store with a list of items, such as a plain `simpy.Store`.
    if hasattr(store, "items"):
        index = next(i for i, item in enumerate(store.items) if item is packet)
        # Move only the selected object, leaving all remaining FIFO order intact.
        # A real Store.get() schedules the usual SimPy capacity wakeup callbacks.
        store.items.insert(0, store.items.pop(index))

    return store.get()
