"""Priority flow control after IEEE 802.1Qbb and Days' scalar/pfc/threshold.rs.

A packet that arrives at a full queue is lost. With priority flow control (PFC)
the receiving end of a link tells the sending end to stop before that happens,
and to go on once there is room. It does so separately for each priority, so
that stopping one kind of traffic lets the others pass.

Each egress queue counts the waiting bytes that came in over each link, per
priority. When a count reaches XOFF ("transmit off"), the queue sends PAUSE to
the sender on that link. When it has fallen to XON ("transmit on"), the queue
sends RESUME. When adaptive routing puts several outputs under one controller,
only the first request sends PAUSE and the last release sends RESUME:

    waiting bytes
      capacity  -----------------------------  an arrival beyond this is dropped
                     headroom for what is already on its way
      XOFF      -----------------------------  reaching this sends PAUSE
      XON       -----------------------------  falling to this sends RESUME

The room above XOFF is needed because PAUSE takes time to arrive, and packets
keep coming until it does. The formula for it is in
`docs/content/docs/queues/pfc.mdx`.

Days, the author's simulator written in Rust, uses edge-triggered PAUSE and
RESUME: a frame is sent only when the state changes. There is no pause
duration, periodic refresh or expiry timer.
"""

from collections import Counter
from collections.abc import Callable, Hashable
from copy import copy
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

    Thresholds are in bytes: xoff sends PAUSE, xon sends RESUME, and
    buffer_capacity is the most that one link and priority may have waiting.
    They satisfy 0 <= xon < xoff <= buffer_capacity.

    reverse_delay is propagation in seconds, or a function of the upstream
    transmitter returning seconds. Control frames serialize at its line rate.
    Enable host_links to include host transmitters. By default
    reverse_delay is 0 and only switches are paused.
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
        # Store one (xoff, xon, capacity) row, or one row per priority.
        if isinstance(xoff, int) and isinstance(xon, int) and isinstance(buffer_capacity, int):
            self.thresholds = [(xoff, xon, buffer_capacity)]
            self.by_priority = False
        elif isinstance(xoff, list) and isinstance(xon, list) and isinstance(buffer_capacity, list):
            self.thresholds = list(zip(xoff, xon, buffer_capacity, strict=True))
            self.by_priority = True
        else:
            raise ValueError("Give three integer thresholds or three lists.")

        # Check the order of the thresholds, skipping disabled priorities.
        for high, low, limit in self.thresholds:
            if self.by_priority and high == 0:
                continue
            if not 0 <= low < high <= limit:
                raise ValueError("PFC needs 0 <= xon < xoff <= buffer_capacity.")
        self.reverse_delay = reverse_delay
        self.priority = priority
        self.host_links = host_links
        self._requests: Counter[tuple[Any, Hashable]] | None = None

    def for_adaptive_switch(self) -> PFC:
        """Give the outputs of one switch a common count of requests per link and priority."""
        policy = copy(self)
        policy._requests = Counter()
        return policy

    @property
    def shared(self) -> bool:
        """Whether the outputs of one adaptive switch hold a pause together."""
        return self._requests is not None

    def monitor(self, upstream: Any, priority: Hashable) -> PFCMonitor | None:
        """Start a separate counter for a link that can be paused.

        `upstream` is the host or scheduler that sends on the incoming link.
        Returns None if this traffic is not to be paused.
        """

        # Imported here, since the host module imports this one.
        from ns.host.host import Host

        # A packet put in directly has no sender that could be paused.
        if upstream is None or (not self.host_links and isinstance(upstream, Host)):
            return None

        # Find the thresholds of this priority.
        if self.by_priority:
            if not isinstance(priority, int) or not (0 <= priority < len(self.thresholds)):
                raise ValueError(f"No PFC thresholds for priority {priority!r}.")
            high, low, capacity = self.thresholds[priority]
            if high == 0:
                return None
        else:
            high, low, capacity = self.thresholds[0]

        # How long a control frame takes to reach the sender.
        delay = self.reverse_delay
        if not isinstance(delay, (float, int)):
            delay = delay(upstream)
        propagation = to_ns(delay)
        if propagation < 0:
            raise ValueError("reverse_delay must be nonnegative.")

        # A PAUSE or RESUME is 64 bytes, serialized at the link's bit rate.
        latency = serialization_ns(64, upstream.rate) + propagation
        return PFCMonitor(upstream, priority, high, low, capacity, latency, requests=self._requests)


@dataclass
class PFCMonitor:
    """One upstream link and priority feeding one egress queue.

    `xoff`, `xon`, `capacity` and `waiting` are in bytes. `latency` is the
    nanoseconds from the decision until the sender acts on it. `paused` records
    whether this output asks for a pause.
    """

    upstream: Any
    priority: Hashable
    xoff: int
    xon: int
    capacity: int
    latency: int
    waiting: int = 0
    paused: bool = False
    requests: Counter[tuple[Any, Hashable]] | None = None

    def change(self, amount: int, now: int, origin: Origin) -> None:
        """Add on admission, subtract at service and signal only transitions."""
        self.waiting += amount

        # Each output has its own thresholds and remembers its own request.
        if not self.paused and self.waiting >= self.xoff:
            self.paused = True
            receive = self.upstream.pause
        elif self.paused and self.waiting <= self.xon:
            self.paused = False
            receive = self.upstream.resume
        else:
            return

        # No frame or event number while another output holds the pause.
        if self.requests is not None:
            key = self.upstream, self.priority
            before = self.requests[key]
            self.requests[key] += 1 if self.paused else -1
            if before and self.requests[key]:
                return

        # As in Days, the control descriptor and event share one origin number.
        call_at(
            self.upstream.env,
            now + self.latency,
            receive,
            self.priority,
            key=origin.draw(),
        )
