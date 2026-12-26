"""Nonpreemptive service shared by the packet schedulers."""

from collections import defaultdict, deque
from collections.abc import Callable, Hashable
from math import isfinite
from typing import Any

import simpy

from ns.packet.packet import Packet
from ns.scheduler.ecn import ECNRamp
from ns.utils.occupancy import Occupancy
from ns.utils.retained_store import RetainedStore, remove_packet
from ns.utils.schedule import (
    ARRIVAL, SERVICE, Origin, ScheduledEvent, processed, serialization_ns, to_ns,
)


type Classifier = Callable[[Packet], Hashable]
type QueuedPacket = tuple[Hashable, Packet]


def by_flow(packet: Packet) -> Hashable:
    """By default each flow is its own scheduling class."""
    return packet.flow_id


def class_values(
    values: list | dict, name: str, *, positive: bool = True,
) -> dict[Hashable, float]:
    """Index a list by class number or keep the caller's class names."""
    if not isinstance(values, (list, dict)) or not values:
        raise ValueError(f"Provide a nonempty list or dictionary of {name}.")
    pairs = enumerate(values) if isinstance(values, list) else values.items()
    classes: dict[Hashable, float] = {key: value for key, value in pairs}
    if positive and any(
        not isfinite(value) or value <= 0 for value in classes.values()
    ):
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

    With zero_buffer the upstream owns the packet until we release it. With
    zero_downstream_buffer we in turn keep it until downstream releases it.
    Waiting counters exclude both local service and downstream retention.
    """

    def __init__(
        self, env: simpy.Environment, rate: float, flow_classes: Classifier,
        zero_buffer: bool, zero_downstream_buffer: bool, debug: bool,
        origin: Origin | None, waiting_limit: int | None, ecn: ECNRamp | None = None,
    ) -> None:
        if not isfinite(rate) or rate <= 0:
            raise ValueError("rate must be positive and finite.")
        if waiting_limit is not None and (
            not isinstance(waiting_limit, int) or waiting_limit < 0
        ):
            raise ValueError("waiting_limit must be a nonnegative packet count.")
        self.env = env
        self.rate = rate
        self.flow_classes = flow_classes
        self.origin = origin if origin is not None else Origin()
        self.waiting_limit = 0 if waiting_limit is None else waiting_limit
        self.ecn = ecn
        self.debug = debug
        self.out: Any = None
        self.packets_received = 0
        self.packets_dropped = 0
        self.current_packet: Packet | None = None
        self.current_class: Hashable = None
        self.flow_queue_count: defaultdict[Hashable, int] = defaultdict(int)
        self.byte_sizes: defaultdict[Hashable, float] = defaultdict(int)
        self._waiting = Occupancy()
        self._busy = False
        self._admitted = processed(env)

        self.zero_buffer = zero_buffer
        self.zero_downstream_buffer = zero_downstream_buffer
        self.stores: defaultdict[Hashable, RetainedStore] = defaultdict(RetainedStore)
        self.upstream_stores: dict[Packet, Any] = {}
        self.upstream_updates: dict[Packet, Callable[[Packet], None]] = {}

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
        return self._waiting.packets

    def packet_in_service(self) -> Packet | None:
        """Return the packet being serialized, if any."""
        return self.current_packet

    def _enqueue(self, packet: Packet, class_id: Hashable, now: int) -> None:
        raise NotImplementedError

    def _dequeue(self) -> QueuedPacket:
        """Return the class chosen at admission and the packet to serve."""
        raise NotImplementedError

    def put(
        self, packet: Packet,
        upstream_update: Callable[[Packet], None] | None = None,
        upstream_store: Any = None,
    ) -> simpy.Event | None:
        """Admit a packet and wake an idle port, or return None on tail drop."""
        if not isfinite(packet.size) or packet.size < 0:
            raise ValueError("Packet size must be finite and nonnegative.")
        now = to_ns(self.env.now)
        class_id = self.flow_classes(packet)
        if self.ecn is None:
            limit = self.waiting_limit
            full = limit > 0 and self._waiting.for_arrival(now)[0] >= limit
        else:
            depth = self._waiting.for_arrival(now)[1] + packet.size
            full = depth > self.ecn.capacity
            if not full:
                self.ecn.mark(packet, depth, self.origin.number)
        if not full:
            # Validate the class before changing any admission counters.
            self._enqueue(packet, class_id, now)
        self.packets_received += 1
        if (
            self.zero_buffer
            and upstream_update is not None
            and upstream_store is not None
        ):
            self.upstream_updates[packet] = upstream_update
            self.upstream_stores[packet] = upstream_store
        if full:
            self.packets_dropped += 1
            self.update(packet)
            return None

        self.flow_queue_count[class_id] += 1
        self.byte_sizes[class_id] += packet.size
        self._waiting.admit(packet.size)
        if self.zero_downstream_buffer:
            self.stores[class_id].put(packet)
        if not self._busy:
            self._busy = True
            self._schedule_choice(now)
        return self._admitted

    def _schedule_choice(self, now: int) -> None:
        event = ScheduledEvent(self.env, now, SERVICE, self.origin.draw())
        event.callbacks.append(self._choose)

    def _choose(self, event: ScheduledEvent) -> None:
        """Start service only after all arrivals and timers of this instant."""
        now = event.time_ns
        class_id, packet = self._dequeue()
        self.current_packet = packet
        self.current_class = class_id
        self.flow_queue_count[class_id] -= 1
        if self.flow_queue_count[class_id]:
            self.byte_sizes[class_id] -= packet.size
        else:
            self.byte_sizes[class_id] = 0
        self._waiting.depart(packet.size, now)
        if self.debug:
            print(
                f"At {self.env.now} started packet {packet.packet_id} "
                f"in class {class_id}"
            )
        # Convert bytes at the bit rate, rounding each transmission up to ns.
        end = now + serialization_ns(packet.size, self.rate)
        delivery = ScheduledEvent(self.env, end, ARRIVAL, self.origin.draw())
        delivery.callbacks.append(self._deliver)

    def _deliver(self, event: ScheduledEvent) -> None:
        """End service before callbacks, which can synchronously add more work."""
        packet, class_id = self.current_packet, self.current_class
        assert packet is not None
        self.current_packet = None
        self.current_class = None
        if self.zero_downstream_buffer:
            self.out.put(
                packet, upstream_update=self.update,
                upstream_store=self.stores[class_id],
            )
        else:
            self.update(packet)
            self.out.put(packet)

        # Stay busy through callbacks so reentrant puts cannot wake us twice.
        if self._waiting.packets:
            self._schedule_choice(event.time_ns)
        else:
            self._busy = False

    def update(self, packet: Packet) -> None:
        """Propagate a downstream release once, in actual service order."""
        store = self.upstream_stores.pop(packet, None)
        if store is not None:
            callback = self.upstream_updates.pop(packet)
            remove_packet(store, packet)
            callback(packet)
