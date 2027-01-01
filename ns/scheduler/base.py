"""Nonpreemptive service shared by the packet schedulers.

A scheduler is the sending side of a link with several waiting lines, one per
class of packets. Whenever the link is free, a rule (the discipline) says which
waiting packet goes next. "Nonpreemptive" means that a packet being sent is
never interrupted, however urgent the next arrival is.

`Scheduler` does everything that the disciplines share. A subclass only says how
a packet joins its queue (`_enqueue`) and which one goes next (`_dequeue`).

The life of a packet in a scheduler, from left to right:

    admission          waiting            choice            service         departure
    put() ----------> class queue -----> _choose() ------> on the link ---> _depart()
    _admit():          _enqueue()        _dequeue()        8 * size / rate  out.put()
    limits, marking                      _start()          seconds

Admission, choice and departure each happen at one nanosecond. An idle
scheduler has no event pending.

Why is the choice an event of its own, and not made inside `put`? Several
packets can arrive in the same nanosecond, and the discipline must see all of
them before it picks. Suppose a low and then a high priority packet reach an
idle link at the same instant. A choice made inside `put` would send the low
one, only because its event happened to run first. The choice is therefore
scheduled for the same nanosecond, in the SERVICE phase, which runs after all
arrivals and timers (see `ns.utils.schedule`).

Events that fall into the same nanosecond and phase are ordered by a key drawn
from the port's `Origin`: the port with the lower number goes first, so the
outcome comes from the wiring and can be repeated exactly.

Saving the departure event
--------------------------
With a wire behind the scheduler, a packet would take three events per hop: the
choice, the departure and the arrival at the far end of the wire. But once a
packet is chosen, all later times are known. If `out` is the scheduler's own
wire with a fixed delay, `_choose` therefore books the arrival at the far end
right away (see `ns.port.wire`), and the next choice for the moment at which the
link becomes free. That leaves two events per hop.

No event then marks the end of the transmission. Whoever reads or changes the
state first calls `_retire`, which clears the link if that end has passed.

Any other output needs the departure event, because `out.put` must run at the
moment when the last bit has left. So does a packet in a shared buffer, whose
place must be released at that moment.

Stages that share one buffer
----------------------------
Several stages in a row, such as a port and two schedulers, can act as one
queueing system with a single buffer. A packet then takes up its place once,
keeps it while it moves from stage to stage, and frees it only when the last
stage has sent it. Each stage is simple, and together they can express limits
and disciplines that none has alone.

          Port                     Scheduler A               Scheduler B
    zero_downstream_buffer         zero_buffer               zero_buffer
    (holds the place)              zero_downstream_buffer

    put --> [ buffer ] --packet--> [ queues ] ---packet----> [ queues ] ---> out
                 ^                   |    ^                   |
                 +----- release -----+    +----- release -----+

`zero_buffer` says "I take no buffer space, the stage before me still holds the
packet". `zero_downstream_buffer` says "I keep holding the packet until the
stage after me releases it". The release starts at the last stage, when the
packet has left it, and travels backwards. With it come two arguments of `put`:
`upstream_store`, the list from which to take the packet, and `upstream_update`,
the function that frees its place in the counts. Because the later stage may
send packets in a different order, a release names one particular packet.
"""

from collections import Counter, defaultdict, deque
from collections.abc import Callable, Hashable
from fractions import Fraction
from heapq import heapify, heappop
from math import ceil, isfinite
from typing import Any

import simpy

from ns.packet.packet import Packet
from ns.port.port import PortStats
from ns.port.wire import Wire
from ns.scheduler.credit import Credit, CreditReturn, refuse_loss
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.pfc import PFC, PFCMonitor
from ns.scheduler.trim import HIGH, HighQueue, Trim
from ns.utils.occupancy import Occupancy
from ns.utils.retained_store import FORGOTTEN_FLAG, RetainedStore, remove_packet
from ns.utils.schedule import (
    SERVICE,
    TIMER,
    Origin,
    ScheduledEvent,
    call_at,
    processed,
    serialization_ns,
    to_ns,
)

# A classifier maps a packet to its scheduling class. A queued packet travels
# together with that class, which is fixed when the packet is admitted.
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
    """Index a list by class number or keep the caller's class names.

    `[3, 1]` gives class 0 the value 3 and class 1 the value 1. A dictionary maps
    class names to values. With `positive`, every value must be above zero.
    """

    # Turn both forms into one dictionary from class to value.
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


class _Buffer(PortStats):
    """A switch buffer counts the packet in service until its last bit leaves.

    With a booked transmission no event fires at that moment, so every read of
    the counts first lets the scheduler retire a finished packet.
    """

    def put(self, packet: Packet) -> simpy.Event | None:
        # Usually the scheduler admits and counts the packet itself.
        scheduler = self._scheduler
        if self.out is scheduler and scheduler.resident is self:
            return scheduler.put(packet)

        # Settle any prior service before an earlier stage takes over the
        # buffer or hands it back to the scheduler.
        scheduler._retire(to_ns(self.env.now))
        if self.out is scheduler:
            scheduler.resident = self
        return super().put(packet)

    @property
    def packet_count(self) -> int:
        self._scheduler._retire(to_ns(self.env.now))
        return self._packets

    @property
    def byte_size(self) -> float:
        self._scheduler._retire(to_ns(self.env.now))
        return self._bytes


class Scheduler:
    """Choose after arrivals and timers, then transmit to the chosen output.

    A positive waiting_limit counts waiting packets across classes. As in Days,
    the author's simulator written in Rust, zero or None leaves the queue
    unbounded. An ECN ramp replaces this limit with its own byte capacity.
    With telemetry, count wire bytes in tx_bytes. HPCC senders set their rate
    from the queue and link counters stamped on packets at service start.

    With zero_buffer the upstream owns the packet until we release it. With
    zero_downstream_buffer we in turn keep it until downstream releases it.
    Waiting counters exclude both local service and downstream retention.

    Three optional mechanisms act on the queue. ECN marks packets when it grows
    (`ns.scheduler.ecn`). PFC and credits stop the sender before the queue
    overflows (`ns.scheduler.pfc` and `ns.scheduler.credit`). A link takes PFC or
    credits, not both.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    rate: float
        link rate in bits/s. It must be positive and finite.
    flow_classes: function
        maps a packet to its class. The disciplines default to one class per
        flow.
    zero_buffer: bool
        whether the stage before this one holds the packet's buffer place. The
        disciplines default to False.
    zero_downstream_buffer: bool
        whether this stage holds a packet until the next one releases it. The
        disciplines default to False.
    debug: bool
        whether to print each service start. The disciplines default to False.
    origin: Origin or None
        orders events at the same nanosecond. None creates a new one.
    waiting_limit: int or None
        limit in packets on the waiting queue. None and zero are unlimited.
    ecn: ECNRamp or None
        marking rule. None (the default) marks nothing.
    pfc: PFC or None
        pauses the senders into this queue. None (the default) pauses nobody.
    credit: Credit or None
        credits for the outgoing link of this port. None (the default) sends
        without credits.
    telemetry: bool
        whether to stamp HPCC data packets. Defaults to False.
    """

    # Whether packets that skip the discipline would spoil its choices.
    accepts_trimming = True

    # Keep the added link state out of the ordinary attribute dictionary.
    # Large dictionaries slow even plain DRR. Users can still add attributes.
    __slots__ = (
        "__dict__",
        "__weakref__",
        "_admitted",
        "_choice",
        "_current",
        "_default_origin",
        "_end_ns",
        "_free_ns",
        "_has_policy",
        "_high",
        "_monitors",
        "_paused",
        "_priorities",
        "_returns",
        "_waiting",
        "available_credits",
        "credit",
        "ecn",
        "last_hop",
        "packets_trimmed",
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
        # Refuse combinations that cannot work before building any state.
        if pfc is not None and credit is not None:
            raise ValueError("Choose either PFC or credits for flow control.")
        if pfc is not None and pfc.priority is None and flow_classes is not by_flow:
            raise ValueError("Give PFC priority= so that the sender pauses the same packets.")
        if credit is not None and ecn is not None and ecn.mark_at != "arrival":
            raise ValueError("With credits, ECN marks only at arrival.")
        if not isfinite(rate) or rate <= 0:
            raise ValueError("rate must be positive and finite.")
        if waiting_limit is not None and (not isinstance(waiting_limit, int) or waiting_limit < 0):
            raise ValueError("waiting_limit must be a nonnegative packet count.")

        # The link: bits per second, the rule for classes, and the key source.
        self.env = env
        self.rate = rate
        self.flow_classes = flow_classes
        self.origin = origin if origin is not None else Origin()

        # Waiting room in packets, zero for unlimited. ECN has its own capacity
        # in bytes, which takes the place of this one.
        self.waiting_limit = 0 if ecn is not None else (waiting_limit or 0)

        # Without any of these four, admission and service take a short cut.
        self._has_policy = ecn is not None or pfc is not None or credit is not None or telemetry

        # HPCC telemetry: bytes that have started on this link, all flows.
        self.telemetry = telemetry
        self.tx_bytes = 0

        # ECN. If we made the origin ourselves, we remember it: as long as it
        # has not been replaced, its number only reflects creation order, and
        # the marking ramp then draws in sequence instead of by port number.
        self.ecn = ecn
        self._default_origin = self.origin if origin is None else None

        # PFC, as the sender on this link: for each priority, how many receivers
        # have paused it. And as the receiver: the priority and counter of every
        # waiting packet, and one counter per incoming link and priority.
        self.pfc = pfc
        self._paused: Counter[Hashable] = Counter()
        self._priorities: dict[Packet, tuple[Hashable, PFCMonitor | None]] = {}
        self._monitors: dict[tuple[object, Hashable], PFCMonitor | None] = {}

        # Credits, as the sender: units left to spend on this link. As the
        # receiver: the units to give back to each incoming link.
        self.credit = credit
        self.available_credits = credit.initial_credits if credit else 0
        self._returns: dict[object, CreditReturn] = {}

        # Trimming (see `set_trim`): the queue of trimmed and control packets,
        # whether our link ends at a host, and how many packets we trimmed.
        self._high: HighQueue | None = None
        self.last_hop = False
        self.packets_trimmed = 0

        # Where packets go next.
        self.debug = debug
        self.out: Any = None

        # Arrivals that passed the shared buffer (if any), and those among them
        # that this queue then refused. Arrivals that the buffer refuses count
        # only in `resident`.
        self.packets_received = 0
        self.packets_dropped = 0

        # The packet on the link with its class, or None while the link is free.
        # `_end_ns` is when a booked transmission ends, None without a booking.
        # `_free_ns` is when the latest transmission of any kind ends or ended.
        self._current: QueuedPacket | None = None
        self._end_ns: int | None = None
        self._free_ns = -1

        # Waiting packets and bytes per class: up at admission, down when
        # service starts. A class stays listed once it has been seen.
        self.flow_queue_count: defaultdict[Hashable, int] = defaultdict(int)
        self.byte_sizes: defaultdict[Hashable, float] = defaultdict(int)

        # Waiting packets and bytes over all classes, for the limits. Without a
        # limit or a mechanism, only the packet count is kept.
        self._waiting = Occupancy()

        # The buffer of a switch output (see `set_buffer`). It counts a packet
        # until the end of its service, or longer if later stages share it.
        self.resident: PortStats | None = None

        # The pending choice, at most one, and the finished event that `put`
        # returns for every admitted packet.
        self._choice: ScheduledEvent | None = None
        self._admitted = processed(env)

        # Bind the two callbacks once, as on a plain FIFO port.
        self._on_choice = self._choose
        self._on_departure = self._depart

        # Buffer sharing (see the top of this file). `stores` holds, per class,
        # the packets that a later stage has yet to release. The two
        # `upstream_` maps remember how to release a packet in the stage before.
        self.zero_buffer = zero_buffer
        self.zero_downstream_buffer = zero_downstream_buffer
        self.stores: defaultdict[Hashable, RetainedStore] = defaultdict(RetainedStore)
        self.upstream_stores: dict[Packet, Any] = {}
        self.upstream_updates: dict[Packet, Callable[[Packet], None]] = {}

    def set_buffer(self, limit: int | None, name: str) -> PortStats:
        """Attach a switch's resident counters before the first arrival."""
        self.resident = _Buffer(self.env, limit, name, self.debug, out=self)
        return self.resident

    def set_trim(self, trim: Trim, *, last_hop: bool = False) -> None:
        """Trim packets that find no room, instead of dropping them.

        Call this before the first arrival. `last_hop` says that the link ends at
        a host. See `ns.scheduler.trim`.
        """
        if self.pfc is not None or self.credit is not None:
            raise ValueError("Trimming and flow control exclude each other: PFC loses no packet.")
        if not self.accepts_trimming:
            raise ValueError("Trimming does not work with WFQ, whose clock assumes the whole link.")
        if not self.waiting_limit and self.ecn is None:
            raise ValueError("Trimming needs a waiting_limit or an ECN ramp as the limit of data.")
        if self.resident is not None and self.resident.qlimit is not None:
            raise ValueError("Trimming needs a waiting_limit, not a buffer size.")
        self._high = HighQueue(trim)
        self.last_hop = last_hop

    def size(self, queue_id: Hashable) -> int:
        """Return packets waiting in a class."""
        self._retire(to_ns(self.env.now))
        return self.flow_queue_count.get(queue_id, 0)

    def byte_size(self, queue_id: Hashable) -> float:
        """Return bytes waiting in a class."""
        self._retire(to_ns(self.env.now))
        return self.byte_sizes.get(queue_id, 0)

    def all_flows(self) -> list[Hashable]:
        """List observed class IDs in order of first admission."""
        self._retire(to_ns(self.env.now))
        return list(self.flow_queue_count)

    def total_packets(self) -> int:
        """Return the number of packets waiting for local service."""
        self._retire(to_ns(self.env.now))
        return self._waiting.packet_count + (self._high.packet_count if self._high else 0)

    def _retire(self, now: int) -> None:
        """Retire a transmission that ended without an event of its own.

        `now` is in nanoseconds. This clears the link and frees the packet's
        place in the buffer, dated at the end of the transmission. It does
        nothing for an ordinary transmission, which `_depart` ends.
        """
        if self._end_ns is not None and self._end_ns <= now:
            # Only a local buffer can be held by a booked transmission.
            if self.resident is not None:
                assert self._current is not None
                self.resident.depart(self._current[1].size, self._end_ns)
            self._current = None
            self._end_ns = None

    def packet_in_service(self) -> Packet | None:
        """Return the packet being serialized, if any."""
        self._retire(to_ns(self.env.now))
        return self._current[1] if self._current else None

    # The same answer as an attribute, `scheduler.current_packet`.
    current_packet = property(packet_in_service)

    @property
    def current_class(self) -> Hashable:
        """The class of the packet being sent, or None."""
        self._retire(to_ns(self.env.now))
        return self._current[0] if self._current else None

    def _enqueue(self, packet: Packet, class_id: Hashable, now: int) -> None:
        """Add an admitted packet to the waiting queue. `now` is in nanoseconds.

        An unknown class must raise here, before anything else is changed.
        """
        raise NotImplementedError

    def _dequeue(self, peek: bool = False) -> QueuedPacket | None:
        """Choose among unpaused packets. A preview changes no state."""
        raise NotImplementedError

    def pause(self, cls: Hashable) -> None:
        """Block the next transmission of this priority, leaving service alone."""
        now = to_ns(self.env.now)
        self._retire(now)

        # Several receivers can hold the same priority, so count the holds.
        self._paused[cls] += 1

        # The pending choice may now have no packet that is allowed to go.
        if self._choice is not None:
            self._schedule_choice(now)

    def resume(self, cls: Hashable) -> None:
        """Release one receiver's hold, waking only on the last release."""
        now = to_ns(self.env.now)
        self._retire(now)

        # `pop` forgets the priority, so an empty counter means nothing is held.
        if self._paused[cls] > 1:
            self._paused[cls] -= 1
        elif self._paused.pop(cls, 0) and self._waiting.packet_count:
            self._schedule_choice(now)

    def refund(self, units: int) -> None:
        """Restore units and retry the normal discipline on an idle link."""
        if self.credit is None:
            raise ValueError("This link has no credits.")
        now = to_ns(self.env.now)
        self._retire(now)

        # The winner that did not fit before may fit now.
        self.available_credits = self.credit.refund(self.available_credits, units)
        if self._waiting.packet_count:
            self._schedule_choice(now)

    def _open(self, class_id: Hashable, packet: Packet) -> bool:
        """Whether no receiver has paused this waiting packet."""

        # With PFC the pause names the priority noted at admission, which need
        # not be the scheduling class.
        if self.pfc is not None:
            class_id = self._priorities[packet][0]
        return class_id not in self._paused

    def _from_fifo(
        self,
        queue: deque[QueuedPacket],
        peek: bool,
    ) -> QueuedPacket | None:
        """Take the oldest eligible packet of one FIFO queue, or None."""

        # Without a pause, that is simply the head.
        if not self._paused:
            return queue[0] if peek else queue.popleft()

        # Otherwise skip over paused packets, which keep their places.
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
        """Take the eligible packet with the smallest tag from a heap, or None.

        A heap row is (tag, arrival number, queued packet). Equal tags therefore
        go in the order of arrival.
        """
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
        """Check the waiting limit and link before enqueueing or marking.

        `upstream` is the host or scheduler that sent the packet over the incoming
        link, or None. Returns False if the packet must be dropped.
        """
        limit = self.waiting_limit
        if not limit and not self._has_policy:
            # An unlimited queue needs only the packet total between choices.
            self._enqueue(packet, class_id, now)
            self._waiting._packets += 1
            return True

        # The waiting limit. A packet that starts service in this very
        # nanosecond still counts, whichever event ran first.
        if limit and self._waiting.packets_for_arrival(now) >= limit:
            return False

        # PFC: find the counter of this link and priority, creating it at the
        # first packet, and check that the packet fits its share of the buffer.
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

        # A packet larger than all our credits would block the link for good.
        if self.credit and self.credit.units(packet.size) > self.credit.initial_credits:
            raise ValueError("Even the initial credits cannot cover this packet.")

        # ECN: the depth is the waiting bytes including this arrival, without
        # the packet in service. Beyond the capacity the packet is dropped.
        if self.ecn is not None:
            depth = self._waiting.bytes_for_arrival(now) + packet.size
            if depth > self.ecn.capacity:
                return False

        # Class validation must precede any marking or PAUSE side effects.
        self._enqueue(packet, class_id, now)
        if self.ecn is not None and self.ecn.mark_at == "arrival":
            self._mark(packet, depth)

        # Count the bytes on the incoming link, which may send a PAUSE.
        if self.pfc is not None:
            self._priorities[packet] = priority, monitor
            if monitor is not None:
                monitor.change(ceil(packet.size), now, self.origin)

        # Finally add it to the totals of the waiting queue.
        self._waiting.admit(packet.size)

        return True

    def _mark(self, packet: Packet, depth: float) -> None:
        """Let the ramp decide about a mark, from `depth` waiting bytes."""

        # A switch can receive its numbered origins when the links are wired.
        assert self.ecn is not None
        port = None if self.origin is self._default_origin else self.origin.number
        self.ecn.mark(packet, depth, port, self.origin.slot)

    def _admit_or_trim(self, packet: Packet, now: int, upstream: Any) -> tuple[Hashable, bool]:
        """Admit a packet with trimming (Ultra Ethernet 1.1, section 4.1, `OnRX`).

        Returns the class of the packet, and False if it must be dropped.
        """
        high = self._high
        assert high is not None

        # Packets without data and trimmed ones wait in the high queue. They are
        # never marked here, and never trimmed again.
        if packet.trimmed or packet.ack is not None or packet.is_roce_control:
            return HIGH, high.admit_packet(packet, now)

        # Data meets the usual limits, which count data only.
        if self.ecn is not None and packet.size > self.ecn.capacity:
            raise ValueError("This packet would not even fit into an empty queue.")
        class_id = self.flow_classes(packet)
        if self._admit(packet, class_id, now, upstream):
            return class_id, True
        if not packet.trimmable:
            return class_id, False

        # Cut it down. It keeps its mark, and says whether we are its last switch.
        packet.size = min(packet.size, high.trim.size)
        packet.trimmed = 2 if self.last_hop else 1
        kept = high.admit_packet(packet, now)
        self.packets_trimmed += kept
        return HIGH, kept

    def put(
        self,
        packet: Packet,
        upstream_update: Callable[[Packet], None] | None = None,
        upstream_store: Any = None,
    ) -> simpy.Event | None:
        """Admit a packet and wake an idle port, or return None on tail drop.

        "Tail drop" means that the arriving packet is the one thrown away.
        `upstream_update` and `upstream_store` come from an earlier stage that
        keeps the packet's buffer place (see the top of this file). An admitted
        packet returns a finished event that a process can `yield`.
        """
        if not isfinite(packet.size) or packet.size < 0:
            raise ValueError("Packet size must be finite and nonnegative.")
        now = to_ns(self.env.now)
        self._retire(now)

        # Does an earlier stage hold the packet's place? Only `zero_buffer` makes
        # us release it. Without it the earlier buffer would fill up for good.
        retained = upstream_update is not None and upstream_store is not None
        if retained and not self.zero_buffer:
            raise ValueError(FORGOTTEN_FLAG)
        if retained and self._high is not None:
            raise ValueError("No earlier stage can hold the place of a packet that may be trimmed.")

        # The switch's buffer is checked first, unless an earlier stage holds
        # the packet's place already.
        resident = None if retained else self.resident
        if resident is not None and not resident.accepts(packet, now):
            refuse_loss(packet)
            return None

        # Classify once, then apply the limits of the waiting queue.
        upstream = getattr(packet, "upstream", None)
        if self._high is None:
            class_id = self.flow_classes(packet)
            accepted = self._admit(packet, class_id, now, upstream)
        else:
            class_id, accepted = self._admit_or_trim(packet, now, upstream)
        self.packets_received += 1
        if retained:
            self.retain(packet, upstream_update, upstream_store)

        # A dropped packet frees its place in the earlier stage at once.
        if not accepted:
            refuse_loss(packet)
            self.packets_dropped += 1
            if resident is not None:
                resident.packets_dropped += 1
            self.update(packet)
            return None

        # Take up a buffer place and join the per-class counts.
        if resident is not None:
            resident.admit(packet.size)
        self.flow_queue_count[class_id] += 1
        self.byte_sizes[class_id] += packet.size

        # If the incoming link uses credits, note the units to give back when
        # this packet starts service here.
        incoming = getattr(upstream, "credit", None)
        if incoming is not None:
            if upstream not in self._returns:
                self._returns[upstream] = CreditReturn(upstream, incoming)
            self._returns[upstream].waiting += incoming.units(packet.size)
        if self.zero_downstream_buffer:
            self.stores[class_id].put(packet)

        # An eligible arrival may need a choice when the link becomes free.
        if not self._paused or self._open(class_id, packet):
            self._schedule_choice(now)
        return self._admitted

    def _schedule_choice(self, now: int) -> None:
        """Ask for a choice once the link is free, or withdraw it if nothing can go.

        The choice runs in the SERVICE phase of that nanosecond.
        """

        # After a booked packet we know when the link becomes free. After any
        # other packet, `_depart` asks for the next choice.
        if self._end_ns is not None:
            now = self._end_ns
        elif self._current is not None:
            return

        # A pause or a lack of credits can block the winner. The link then
        # waits: it does not look for another packet that would fit.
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

        # One pending choice is enough for any number of arrivals.
        if self._choice is None:
            self._choice = call_at(self.env, now, self._on_choice, now, SERVICE, self.origin.draw())

    def _start(self, packet: Packet, now: int) -> None:
        """Charge the selected packet and free its space on the incoming link."""

        # HPCC: stamp the data with (bytes still waiting, time in ns, bytes sent
        # before this packet, link rate in bits/s, link number).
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

        # Spend credits for the outgoing link.
        if self.credit is not None:
            self.available_credits -= self.credit.units(packet.size)

        # The packet leaves the PFC count of its incoming link: maybe RESUME.
        if self.pfc is not None:
            _, monitor = self._priorities.pop(packet)
            if monitor is not None:
                monitor.change(-ceil(packet.size), now, self.origin)

        # Its room here is free, so its credits go back to the sender.
        if self._returns:
            batch = self._returns.get(getattr(packet, "upstream", None))
            if batch is not None:
                batch.release(packet.size, now, self.origin)

    def _choose(self, now: int) -> None:
        """Start service only after all arrivals and timers of this instant."""

        self._retire(now)

        # Ask the discipline for the winner and put it on the link. Trimmed and
        # control packets go first, without asking it.
        self._choice = None
        high = self._high
        if high is not None and high.packets:
            winner = HIGH, high.packets.popleft()
        else:
            winner = self._dequeue()
        assert winner is not None
        class_id, packet = winner
        self._current = winner

        # The packet no longer waits. An empty class is set to exactly zero
        # bytes, so fractional sizes leave no rounding residue.
        self.flow_queue_count[class_id] -= 1
        if self.flow_queue_count[class_id]:
            self.byte_sizes[class_id] -= packet.size
        else:
            self.byte_sizes[class_id] = 0

        # Keep the totals the same way `_admit` counted them.
        if class_id is HIGH and high is not None:
            high.depart(packet.size, now)
        elif self._has_policy or self.waiting_limit:
            self._waiting.depart(packet.size, now)

            # The mark at departure looks at the bytes left behind in the queue.
            if self.ecn is not None and self.ecn.mark_at == "departure":
                self._mark(packet, self._waiting.byte_size)
        else:
            self._waiting._packets -= 1

        # Telemetry, credits and PFC act at the start of service.
        if self._has_policy or self._returns:
            self._start(packet, now)
        if self.debug:
            print(f"At {self.env.now} started packet {packet.packet_id} in class {class_id}")

        # Convert bytes at the bit rate, rounding each transmission up to ns.
        end = self._free_ns = now + serialization_ns(packet.size, self.rate)

        # The next hop finds the sender of this link here (for PFC and credits).
        # `_start` above still needed the sender of the link before.
        setattr(packet, "upstream", self)
        out = self.out

        # Some packets need their departure event even with a wire of our own.
        separate = (
            # A later stage shares our buffer: it must get the packet, with the
            # means to release its place, at `end`.
            self.zero_downstream_buffer
            # An earlier stage holds the packet's place: it is given back at
            # `end`.
            or packet in self.upstream_stores
            # The link uses credits: the next choice must see the credits of
            # that moment.
            or self.credit is not None
        )

        # The short way also needs a plain wire that has our origin, so that we
        # are its only sender, and a fixed delay (see `ns.port.wire`).
        if self.pfc is not None and self.pfc.shared:
            # A RESUME can wake a sibling output at this same instant. All
            # arrivals must draw their service keys before a completion does.
            call_at(self.env, end, self._on_departure, (end, out), TIMER, self.origin.draw())
            # Reserve the arrival now, before a sibling can send a later
            # RESUME that reaches the neighbour in the same nanosecond.
            self.origin.arrival_key = self.origin.draw()
        elif not separate and type(out) is Wire and out.origin is self.origin and out.fixed_ns:
            # Book the arrival now. `_retire` will free the link at `end`.
            self._end_ns = end
            out.carry(packet, end)

            # No departure event will ask for the next choice, so ask now.
            if self._waiting._packets or (high is not None and high.packets):
                self._schedule_choice(end)
        else:
            # Ordinary way: `_depart` runs when the last bit has left.
            call_at(self.env, end, self._on_departure, (end, out), key=self.origin.draw())

    def _depart(self, departure: tuple[int, Any]) -> None:
        """End ordinary service before any callback can put a packet right back."""
        end, out = departure
        assert self._current is not None
        class_id, packet = self._current
        self._current = None

        # A later stage takes over the release, or we free the place now.
        here = self.resident is not None and packet not in self.upstream_stores
        if self.zero_downstream_buffer:
            out.put(
                packet,
                upstream_update=self.resident.update if here else self.update,
                upstream_store=self.stores[class_id],
            )
        else:
            if here:
                self.resident.depart(packet.size, end)
            else:
                self.update(packet)
            out.put(packet)

        # `out.put` may have handed us a new packet, which already asked.
        if self._waiting._packets or (self._high is not None and self._high.packets):
            self._schedule_choice(end)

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
        """Propagate a downstream release once, in actual service order.

        Takes the packet out of the earlier stage's store and tells that stage to
        free its place. Without an earlier stage, or a second time, it does
        nothing.
        """
        store = self.upstream_stores.pop(packet, None)
        if store is not None:
            callback = self.upstream_updates.pop(packet)
            remove_packet(store, packet)
            callback(packet)
