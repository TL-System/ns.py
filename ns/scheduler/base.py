"""Nonpreemptive service shared by the packet schedulers."""

from collections import Counter, defaultdict, deque
from collections.abc import Callable, Hashable
from fractions import Fraction
from heapq import heapify, heappop
from math import ceil, isfinite
from typing import Any

import simpy

from ns.packet.packet import Packet
from ns.port.port import PortStats
from ns.scheduler.credit import Credit, CreditReturn, refuse_loss
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.pfc import PFC, PFCMonitor
from ns.utils.occupancy import Occupancy
from ns.utils.retained_store import RetainedStore, remove_packet
from ns.utils.schedule import (
    SERVICE,
    Origin,
    ScheduledEvent,
    call_at,
    processed,
    serialization_ns,
    to_ns,
)

type Classifier = Callable[[Packet], Hashable]
type QueuedPacket = tuple[Hashable, Packet]


def by_flow(packet: Packet) -> Hashable:
    """By default each flow is its own scheduling class."""
    return packet.flow_id


def class_values(
    values: list | dict,
    name: str,
    *,
    positive: bool = True,
) -> dict[Hashable, float]:
    """Index a list by class number or keep the caller's class names."""
    if not isinstance(values, (list, dict)) or not values:
        raise ValueError(f"Provide a nonempty list or dictionary of {name}.")
    pairs = enumerate(values) if isinstance(values, list) else values.items()
    classes: dict[Hashable, float] = {key: value for key, value in pairs}
    if positive and any(not isfinite(value) or value <= 0 for value in classes.values()):
        raise ValueError(f"All {name} must be positive and finite.")
    return classes


def class_order(weights: dict[Hashable, float]) -> tuple[Hashable, ...]:
    """Use Days' numeric order, or dictionary order for named classes."""
    numbers = [key for key in weights if isinstance(key, int)]
    return tuple(sorted(numbers)) if len(numbers) == len(weights) else tuple(weights)


class FIFO[T](deque[T]):
    """A waiting queue with a readable store.items view for existing monitors."""

    @property
    def items(self) -> list[T]:
        return list(self)


class Scheduler:
    """Choose after arrivals and timers, then deliver after serialization.

    Subclasses enqueue a packet in its mapped class and select the next packet.
    Rates are bits per second. A positive waiting_limit counts waiting packets
    across classes. As in Days, zero or None leaves the queue unbounded.
    An ECN ramp replaces this limit with its own byte capacity.
    An optional Origin orders events from this port at equal times.
    With telemetry, count all wire bytes in tx_bytes and stamp HPCC data
    with the waiting queue and link counters at service start.

    With zero_buffer the upstream owns the packet until we release it. With
    zero_downstream_buffer we in turn keep it until downstream releases it.
    Waiting counters exclude both local service and downstream retention.
    """

    # Keep the added link state out of the ordinary attribute dictionary.
    # Large dictionaries slow even plain DRR. Users can still add attributes.
    __slots__ = (
        "__dict__",
        "__weakref__",
        "_admitted",
        "_choice",
        "_default_origin",
        "_has_policy",
        "_monitors",
        "_paused",
        "_priorities",
        "_returns",
        "_waiting",
        "available_credits",
        "credit",
        "ecn",
        "pfc",
        "resident",
        "telemetry",
        "tx_bytes",
    )

    def __init__(
        self,
        env: simpy.Environment,
        rate: float,
        flow_classes: Classifier,
        zero_buffer: bool,
        zero_downstream_buffer: bool,
        debug: bool,
        origin: Origin | None,
        waiting_limit: int | None,
        ecn: ECNRamp | None = None,
        pfc: PFC | None = None,
        credit: Credit | None = None,
        telemetry: bool = False,
    ) -> None:
        if pfc is not None and credit is not None:
            raise ValueError("Choose either PFC or credits for flow control.")
        if pfc is not None and pfc.priority is None and flow_classes is not by_flow:
            raise ValueError("Give PFC priority= so that the sender pauses the same packets.")
        if not isfinite(rate) or rate <= 0:
            raise ValueError("rate must be positive and finite.")
        if waiting_limit is not None and (not isinstance(waiting_limit, int) or waiting_limit < 0):
            raise ValueError("waiting_limit must be a nonnegative packet count.")
        self.env = env
        self.rate = rate
        self.flow_classes = flow_classes
        self.origin = origin if origin is not None else Origin()
        self.waiting_limit = 0 if ecn is not None else (waiting_limit or 0)
        self._has_policy = ecn is not None or pfc is not None or credit is not None or telemetry
        self.telemetry = telemetry
        self.tx_bytes = 0
        self.ecn = ecn
        self._default_origin = self.origin if origin is None else None
        self.pfc = pfc
        self._paused: Counter[Hashable] = Counter()
        self._priorities: dict[Packet, tuple[Hashable, PFCMonitor | None]] = {}
        self._monitors: dict[tuple[object, Hashable], PFCMonitor | None] = {}
        self.credit = credit
        self.available_credits = credit.initial_credits if credit else 0
        self._returns: dict[object, CreditReturn] = {}
        self.debug = debug
        self.out: Any = None
        self.packets_received = 0
        self.packets_dropped = 0
        self.current_packet: Packet | None = None
        self.current_class: Hashable = None
        self.flow_queue_count: defaultdict[Hashable, int] = defaultdict(int)
        self.byte_sizes: defaultdict[Hashable, float] = defaultdict(int)
        self._waiting = Occupancy()
        self.resident: PortStats | None = None
        self._choice: ScheduledEvent | None = None
        self._admitted = processed(env)

        self.zero_buffer = zero_buffer
        self.zero_downstream_buffer = zero_downstream_buffer
        self.stores: defaultdict[Hashable, RetainedStore] = defaultdict(RetainedStore)
        self.upstream_stores: dict[Packet, Any] = {}
        self.upstream_updates: dict[Packet, Callable[[Packet], None]] = {}

    @property
    def delay(self) -> float:
        """A scheduler adds no propagation. Only a plain FIFO Port can."""
        return 0

    @delay.setter
    def delay(self, _: float) -> None:
        raise ValueError("A scheduled output has no delay of its own. Connect its out to a Wire.")

    def set_buffer(self, limit: int | None, name: str) -> PortStats:
        """Attach a switch's resident counters before the first arrival."""
        self.resident = PortStats(self.env, limit, name, self.debug, out=self)
        return self.resident

    def size(self, queue_id: Hashable) -> int:
        """Return packets waiting in a class."""
        return self.flow_queue_count.get(queue_id, 0)

    def byte_size(self, queue_id: Hashable) -> float:
        """Return bytes waiting in a class."""
        return self.byte_sizes.get(queue_id, 0)

    def all_flows(self) -> list[Hashable]:
        """List observed class IDs in order of first admission."""
        return list(self.flow_queue_count)

    def total_packets(self) -> int:
        """Return the number of packets waiting for local service."""
        return self._waiting.packet_count

    def packet_in_service(self) -> Packet | None:
        """Return the packet being serialized, if any."""
        return self.current_packet

    def _enqueue(self, packet: Packet, class_id: Hashable, now: int) -> None:
        raise NotImplementedError

    def _dequeue(self, peek: bool = False) -> QueuedPacket | None:
        """Choose among unpaused packets. A preview changes no state."""
        raise NotImplementedError

    def pause(self, cls: Hashable) -> None:
        """Block the next transmission of this priority, leaving service alone."""
        self._paused[cls] += 1
        if self._choice is not None:
            self._schedule_choice(to_ns(self.env.now))

    def resume(self, cls: Hashable) -> None:
        """Release one receiver's hold, waking only on the last release."""
        if self._paused[cls] > 1:
            self._paused[cls] -= 1
        elif self._paused.pop(cls, 0) and self._waiting.packet_count:
            self._schedule_choice(to_ns(self.env.now))

    def refund(self, units: int) -> None:
        """Restore units and retry the normal discipline on an idle link."""
        if self.credit is None:
            raise ValueError("This link has no credits.")
        self.available_credits = self.credit.refund(self.available_credits, units)
        if self._waiting.packet_count:
            self._schedule_choice(to_ns(self.env.now))

    def _open(self, class_id: Hashable, packet: Packet) -> bool:
        if self.pfc is not None:
            class_id = self._priorities[packet][0]
        return class_id not in self._paused

    def _from_fifo(
        self,
        queue: deque[QueuedPacket],
        peek: bool,
    ) -> QueuedPacket | None:
        if not self._paused:
            return queue[0] if peek else queue.popleft()
        for i, item in enumerate(queue):
            if self._open(*item):
                if not peek:
                    del queue[i]
                return item
        return None

    def _from_heap[T: (float, Fraction)](
        self,
        queue: list[tuple[T, int, QueuedPacket]],
        peek: bool,
    ) -> QueuedPacket | None:
        if not self._paused or self._open(*queue[0][2]):
            return queue[0][2] if peek else heappop(queue)[2]
        # A paused head stays in the heap with its original tag and tie order.
        winner = min((row for row in queue if self._open(*row[2])), default=None)
        if winner is None:
            return None
        if not peek:
            queue.remove(winner)
            heapify(queue)
        return winner[2]

    def _head(self, key: Hashable, queue: deque[Packet]) -> int | None:
        """First eligible packet within one round-robin scheduling class."""
        for index, packet in enumerate(queue):
            if self._open(key, packet):
                return index
        return None

    def _admit(
        self,
        packet: Packet,
        class_id: Hashable,
        now: int,
        upstream: Any,
    ) -> bool:
        """Check the waiting limit and link before enqueueing or marking."""
        limit = self.waiting_limit
        if not limit and not self._has_policy:
            # An unlimited queue needs only the packet total between choices.
            self._enqueue(packet, class_id, now)
            self._waiting._packets += 1
            return True
        if limit and self._waiting.packets_for_arrival(now) >= limit:
            return False
        monitor = None
        priority = class_id
        if self.pfc is not None:
            if self.pfc.priority is not None:
                priority = self.pfc.priority(packet)
            link = upstream, priority
            if link not in self._monitors:
                self._monitors[link] = self.pfc.monitor(*link)
            monitor = self._monitors[link]
            # Whole bytes keep the count exact, so a drained link reads zero.
            size = ceil(packet.size)
            if monitor is not None and monitor.waiting + size > monitor.capacity:
                return False
        if self.credit and self.credit.units(packet.size) > self.credit.initial_credits:
            raise ValueError("Even the initial credits cannot cover this packet.")
        if self.ecn is not None:
            depth = self._waiting.bytes_for_arrival(now) + packet.size
            if depth > self.ecn.capacity:
                return False
        # Class validation must precede any marking or PAUSE side effects.
        self._enqueue(packet, class_id, now)
        if self.ecn is not None:
            # A switch can receive its numbered origins when the links are wired.
            port = None if self.origin is self._default_origin else self.origin.number
            self.ecn.mark(packet, depth, port)
        if self.pfc is not None:
            self._priorities[packet] = priority, monitor
            if monitor is not None:
                monitor.change(ceil(packet.size), now, self.origin)
        self._waiting.admit(packet.size)
        return True

    def put(
        self,
        packet: Packet,
        upstream_update: Callable[[Packet], None] | None = None,
        upstream_store: Any = None,
    ) -> simpy.Event | None:
        """Admit a packet and wake an idle port, or return None on tail drop."""
        if not isfinite(packet.size) or packet.size < 0:
            raise ValueError("Packet size must be finite and nonnegative.")
        now = to_ns(self.env.now)
        # A hand-wired zero-buffer sender already owns the packet.
        retained = upstream_update is not None and upstream_store is not None
        resident = None if self.zero_buffer and retained else self.resident
        if resident is not None and not resident.accepts(packet, now):
            refuse_loss(packet)
            return None

        class_id = self.flow_classes(packet)
        upstream = getattr(packet, "upstream", None)
        accepted = self._admit(packet, class_id, now, upstream)
        self.packets_received += 1
        if self.zero_buffer and retained:
            self.retain(packet, upstream_update, upstream_store)
        if not accepted:
            refuse_loss(packet)
            self.packets_dropped += 1
            if resident is not None:
                resident.packets_dropped += 1
            self.update(packet)
            return None

        if resident is not None:
            resident.admit(packet.size)
        self.flow_queue_count[class_id] += 1
        self.byte_sizes[class_id] += packet.size
        incoming = getattr(upstream, "credit", None)
        if incoming is not None:
            if upstream not in self._returns:
                self._returns[upstream] = CreditReturn(upstream, incoming)
            self._returns[upstream].waiting += incoming.units(packet.size)
        if self.zero_downstream_buffer:
            self.stores[class_id].put(packet)
        if self.current_packet is None and (not self._paused or self._open(class_id, packet)):
            self._schedule_choice(now)
        return self._admitted

    def _schedule_choice(self, now: int) -> None:
        if self.current_packet is not None:
            return
        if self.credit is not None or self._paused:
            # Preview the ordinary winner without spending a round-robin grant.
            # New arrivals can change it even within the same nanosecond.
            head = self._dequeue(peek=True)
            if head is None or (
                self.credit and self.credit.units(head[1].size) > self.available_credits
            ):
                if self._choice is not None:
                    self._choice.cancel()
                    self._choice = None
                return
        if self._choice is None:
            self._choice = call_at(self.env, now, self._choose, now, SERVICE, self.origin.draw())

    def _start(self, packet: Packet, now: int) -> None:
        """Charge the selected packet and free its space on the incoming link."""
        if self.telemetry:
            # The frame just left the queue but has yet to cross the link.
            if packet.kind == "hpcc_data":
                hop = (
                    ceil(self._waiting.byte_size),
                    now,
                    self.tx_bytes,
                    int(self.rate),
                    self.origin.number,
                )
                packet.hops += (hop,)
            self.tx_bytes += ceil(packet.size)
        if self.credit is not None:
            self.available_credits -= self.credit.units(packet.size)
        if self.pfc is not None:
            _, monitor = self._priorities.pop(packet)
            if monitor is not None:
                monitor.change(-ceil(packet.size), now, self.origin)
        if self._returns:
            batch = self._returns.get(getattr(packet, "upstream", None))
            if batch is not None:
                batch.release(packet.size, now, self.origin)

    def _choose(self, now: int) -> None:
        """Start service only after all arrivals and timers of this instant."""
        self._choice = None
        winner = self._dequeue()
        assert winner is not None
        class_id, packet = winner
        self.current_packet = packet
        self.current_class = class_id
        self.flow_queue_count[class_id] -= 1
        if self.flow_queue_count[class_id]:
            self.byte_sizes[class_id] -= packet.size
        else:
            self.byte_sizes[class_id] = 0
        if self._has_policy or self.waiting_limit:
            self._waiting.depart(packet.size, now)
        else:
            self._waiting._packets -= 1
        if self._has_policy or self._returns:
            self._start(packet, now)
        if self.debug:
            print(f"At {self.env.now} started packet {packet.packet_id} in class {class_id}")
        # Convert bytes at the bit rate, rounding each transmission up to ns.
        end = now + serialization_ns(packet.size, self.rate)
        call_at(self.env, end, self._deliver, end, key=self.origin.draw())

    def _deliver(self, now: int) -> None:
        """End service before callbacks, which can synchronously add more work."""
        packet, class_id = self.current_packet, self.current_class
        assert packet is not None
        self.current_packet = None
        self.current_class = None
        setattr(packet, "upstream", self)
        if self.zero_downstream_buffer:
            # The later stage frees the packet's place, here or further upstream.
            here = self.resident is not None and packet not in self.upstream_stores
            self.out.put(
                packet,
                upstream_update=self.resident.update if here else self.update,
                upstream_store=self.stores[class_id],
            )
        else:
            if self.resident is not None and packet not in self.upstream_stores:
                self.resident.depart(packet.size, now)
            else:
                self.update(packet)
            self.out.put(packet)

        # A reentrant put may have already requested this choice.
        if self._waiting.packet_count:
            self._schedule_choice(now)

    def retain(
        self,
        packet: Packet,
        update: Callable[[Packet], None],
        store: Any,
    ) -> None:
        """Remember where to release an accepted packet after service."""
        self.upstream_updates[packet] = update
        self.upstream_stores[packet] = store

    def update(self, packet: Packet) -> None:
        """Propagate a downstream release once, in actual service order."""
        store = self.upstream_stores.pop(packet, None)
        if store is not None:
            callback = self.upstream_updates.pop(packet)
            remove_packet(store, packet)
            callback(packet)
