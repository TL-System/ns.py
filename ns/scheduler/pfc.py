"""Priority flow control after IEEE 802.1Qbb and Days' scalar/pfc/threshold.rs.

Days uses edge-triggered PAUSE and RESUME. There is no pause duration,
periodic refresh or expiry timer.
"""

from collections.abc import Callable, Hashable
from dataclasses import dataclass
from typing import Any

from ns.packet.packet import Packet
from ns.utils.schedule import Origin, call_at, serialization_ns, to_ns


class PFC:
    """Monitor waiting bytes per incoming link and priority at each egress.

    Give one set of byte thresholds or lists indexed by priority. A zero
    XOFF in a list disables that priority. The priority defaults to the
    flow ID. Give priority= if the queues map flows to scheduling classes,
    so that the sender holds the packets that the receiver meant.

    reverse_delay is propagation in seconds, or a function of the upstream
    transmitter returning seconds. Control frames serialize at its line rate.
    Enable host_links to include host transmitters.
    """

    def __init__(
        self,
        xoff: int | list[int],
        xon: int | list[int],
        buffer_capacity: int | list[int],
        reverse_delay: float | Callable[[Any], float] = 0,
        *,
        priority: Callable[[Packet], Hashable] | None = None,
        host_links: bool = False,
    ) -> None:
        if (
            isinstance(xoff, int)
            and isinstance(xon, int)
            and isinstance(buffer_capacity, int)
        ):
            self.thresholds = [(xoff, xon, buffer_capacity)]
            self.by_priority = False
        elif (
            isinstance(xoff, list)
            and isinstance(xon, list)
            and isinstance(buffer_capacity, list)
        ):
            self.thresholds = list(zip(xoff, xon, buffer_capacity, strict=True))
            self.by_priority = True
        else:
            raise ValueError("Give three integer thresholds or three lists.")
        for high, low, limit in self.thresholds:
            if self.by_priority and high == 0:
                continue
            if not 0 <= low < high <= limit:
                raise ValueError("PFC needs 0 <= xon < xoff <= buffer_capacity.")
        self.reverse_delay = reverse_delay
        self.priority = priority
        self.host_links = host_links

    def monitor(self, upstream: Any, priority: Hashable) -> PFCMonitor | None:
        """Start a separate counter for a link that can be paused."""
        from ns.host.host import Host

        if upstream is None or (not self.host_links and isinstance(upstream, Host)):
            return None
        if self.by_priority:
            if not isinstance(priority, int) or not (
                0 <= priority < len(self.thresholds)
            ):
                raise ValueError(f"No PFC thresholds for priority {priority!r}.")
            high, low, capacity = self.thresholds[priority]
            if high == 0:
                return None
        else:
            high, low, capacity = self.thresholds[0]
        delay = self.reverse_delay
        if not isinstance(delay, (float, int)):
            delay = delay(upstream)
        propagation = to_ns(delay)
        if propagation < 0:
            raise ValueError("reverse_delay must be nonnegative.")
        # A PAUSE or RESUME is 64 bytes, serialized at the link's bit rate.
        latency = serialization_ns(64, upstream.rate) + propagation
        return PFCMonitor(upstream, priority, high, low, capacity, latency)


@dataclass
class PFCMonitor:
    """One upstream link and priority feeding one egress queue."""

    upstream: Any
    priority: Hashable
    xoff: int
    xon: int
    capacity: int
    latency: int
    waiting: int = 0
    paused: bool = False

    def change(self, amount: int, now: int, origin: Origin) -> None:
        """Add on admission, subtract at service and signal only transitions."""
        self.waiting += amount
        if not self.paused and self.waiting >= self.xoff:
            self.paused = True
            receive = self.upstream.pause
        elif self.paused and self.waiting <= self.xon:
            self.paused = False
            receive = self.upstream.resume
        else:
            return
        # As in Days, the control descriptor and event share one origin number.
        call_at(
            self.upstream.env,
            now + self.latency,
            receive,
            self.priority,
            key=origin.draw(),
        )
