"""A network card shared by the flows of one host.

A host has one link, and the card puts one packet at a time onto it. Putting all its bits there
takes time ("serialization"), and whatever else wants to leave has to wait. This module decides who
goes next. Two kinds of traffic share the card.

* Ready packets: TCP data and ACKs, packets of plain sources and of `DCQCNSource`, and replies of
  RoCE receivers. Their owners build them and put them into the card's transmit queue,
  `host.tx.put`.
* RoCE senders (RoCE is RDMA, remote direct memory access, over Converged Ethernet). They queue no
  packets. A sender that may send says that it is waiting, and builds one frame (its packet) only
  when the card chooses it. The frame thus reflects the latest ACKs, and no backlog of frames can
  form inside the host.

Who goes first:

1. RoCE control packets: ACKs, NACKs and CNPs (the replies that tell a sender what arrived, or to
   slow down). They are small, and a late reply makes the sender react late.
2. Everything else takes turns ("round robin"). Each RoCE sender has a permanent "place", a number
   in the order in which the senders registered. A "turn" is the right to send one frame. The turn
   goes to the next waiting place after the sender served last. The whole transmit queue counts
   as one more sender, whose place is after all the others.

The card decides when it is free, in the last phase of that nanosecond, after all packet arrivals
and timers of the same instant (see `ns/utils/schedule.py`). The winner thus does not depend on
which of those events happens to run first.

Flow control can hold the card back, so that the switch at the other end of the link does not have
to drop packets. With PFC (priority flow control) the switch pauses one priority, a class of
traffic, and the card skips it. With credits, the card may send only as many bytes as the switch
has reserved room for.

Once a packet is chosen, the card knows when its last bit will leave. Ordinarily an event at that
time hands the packet to `host.out`. If `host.out` is the card's own `Wire` with a fixed delay, the
card instead books the arrival at the far end at once, and saves that event (see
`ns.port.wire`).
"""

from bisect import bisect_left
from collections import Counter
from collections.abc import Hashable
from heapq import heapify, heappop, heappush
from itertools import count
from operator import attrgetter
from typing import TYPE_CHECKING, Any

import simpy

from ns.packet.packet import Packet
from ns.port.wire import Wire
from ns.scheduler.credit import Credit
from ns.scheduler.pfc import PFC
from ns.utils.schedule import (
    SERVICE,
    Origin,
    ScheduledEvent,
    call_at,
    processed,
    serialization_ns,
    to_ns,
)

if TYPE_CHECKING:
    from ns.demux.flow_label import FlowLabels
    from ns.packet.roce_generator import RoCEPacketGenerator
    from ns.scheduler.trim import Trim
    from ns.topos.routing import SprayFeedback


class Host:
    """Connect local senders and receivers to one link of `rate` bits/s.

    Register each endpoint by flow ID in ``senders`` or ``receivers``. Connect
    their outputs, including a receiver's replies, to ``host.tx``. A RoCE
    sender registers for turns instead and builds a frame only when chosen.
    Connect ``host.out`` to a Wire for propagation or directly to the next
    element. Incoming packets go to ``host.put``. Flow IDs must be sortable to
    break ties in the transmit queue.

    Each transmission gets a unique ``uid`` without changing the sender's
    ``packet_id``. IDs start at zero locally. With numbered origins, give every
    host the same process_count (hosts plus switch ports) to interleave their
    IDs as in Days' executor/src/event.rs.

    A PFC receiver can pause the card by flow ID. For a custom priority,
    pass the same pfc option here and give each RoCE sender its data priority.
    With credits, the chosen frame must fit before any packet can leave.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    rate: float
        the speed of the link in bits/s, positive.
    origin: Origin or None
        orders the card's events among others at the same nanosecond. Defaults
        to None, which creates one.
    process_count: int or None
        the step between two IDs of this host. Defaults to None: IDs 0, 1, 2...
    pfc: PFC or None
        priority flow control of the link. Defaults to None.
    credit: Credit or None
        credit flow control of the link. Defaults to None. Not with `pfc`.
    """

    def __init__(
        self,
        env: simpy.Environment,
        rate: float,
        *,
        origin: Origin | None = None,
        process_count: int | None = None,
        pfc: PFC | None = None,
        credit: Credit | None = None,
    ) -> None:
        if rate <= 0:
            raise ValueError("Host rate must be positive.")
        if pfc is not None and credit is not None:
            raise ValueError("Choose either PFC or credits for flow control.")

        # The clock and the link speed in bits/s.
        self.env = env
        self.rate = rate

        # PFC: for each paused priority, how many receivers hold it. A priority
        # that nobody holds has no entry.
        self.pfc = pfc
        self._paused: Counter[Hashable] = Counter()

        # Credits: the room left at the other end of the link, counted in units
        # of `credit.unit_bytes` bytes.
        self.credit = credit
        self.available_credits = credit.initial_credits if credit else 0

        # The source of this host's event keys and of its transmission IDs. A
        # step of `process_count` keeps the IDs of different hosts apart.
        self.origin = origin if origin is not None else Origin()
        self._ids = count()
        if process_count is not None:
            if not 0 <= self.origin.number < process_count:
                raise ValueError("Host number must be in range(process_count).")
            self._ids = count(self.origin.number, process_count)

        # The endpoints on this host by flow ID, and for each routed flow that
        # starts here the number of switches on its path. HPCC reserves room for
        # one telemetry stamp per switch, and Swift's target delay counts links.
        self.senders: dict[Hashable, Any] = {}
        self.receivers: dict[Hashable, Any] = {}
        self.switch_hops: dict[Hashable, int] = {}

        # The labels of the flows that start here and are routed by label.
        self.flow_labels: dict[Hashable, FlowLabels] = {}

        # The flows that start here and whose packets can overtake each other, because switches
        # route them by load. Senders with Go-back-N refuse them, and so does BBR.
        self.reordered_flows: set[Hashable] = set()

        # The flows that start here and are sprayed. BBR refuses them too.
        self.sprayed_flows: set[Hashable] = set()

        # Only flows that avoid marked entropy values need state on this host.
        self.spray_feedback: dict[Hashable, SprayFeedback] = {}

        # The trimming of the switches, if any, for the checks of `SelectiveRoCE`.
        self.trim: Trim | None = None

        # The way out: everything is sent through `tx` onto `out`.
        self.tx = _TransmitQueue(self)
        self.packets_sent = 0
        self.out: Any = None

    def next_packet_id(self) -> int:
        """Reserve a transmission ID. Assign it to packet.uid before enqueueing."""
        return next(self._ids)

    def pause(self, cls: Hashable) -> None:
        """Hold a priority from the next service decision onward.

        A packet that the card is already sending finishes.
        """
        self._paused[cls] += 1
        self.tx.reconsider()

    def resume(self, cls: Hashable) -> None:
        """Lift one hold, allowing service once every receiver has resumed."""

        # Several receivers may hold one priority. Only the last RESUME frees it.
        if self._paused[cls] > 1:
            self._paused[cls] -= 1
        elif self._paused.pop(cls, 0):
            self.tx.reconsider()

    def refund(self, units: int) -> None:
        """Return receive space and retry the head of the queue.

        `units` are credits of `credit.unit_bytes` bytes each.
        """
        if self.credit is None:
            raise ValueError("This link has no credits.")
        self.available_credits = self.credit.refund(self.available_credits, units)
        self.tx.reconsider()

    def put(self, packet: Packet) -> None:
        """Deliver data to its receiver or feedback to the original sender."""
        flow = packet.flow_id

        # Data finds a receiver here. An ACK or CNP finds no receiver for its
        # flow on the sender's host, only the sender.
        receiver = self.receivers.get(flow)
        if receiver is not None:
            receiver.put(packet)
            return

        sender = self.senders.get(flow)
        if sender is None:
            raise ValueError(
                f"No receiver or sender registered for flow {flow!r}. "
                "Pass sink= to the source or register the sink in host.receivers."
            )

        # A reply that reports congestion puts a hold on the entropy value
        # that its data packet used (see `ns.topos.routing.SprayFeedback`).
        # Apply the echo before the sender can send in response to it.
        # DCTCP and selective RoCE set ECE. A CNP is itself a mark. A selective
        # NACK follows a rule of its own, which only its sender can check.
        if (
            self.spray_feedback
            and (packet.ece or packet.kind == "dcqcn_cnp")
            and packet.kind != "roce_selective_nack"
        ):
            spray = self.spray_feedback.get(flow)
            if spray is not None and packet.spray_value is not None:
                spray.penalize(packet.spray_value, to_ns(self.env.now))

        sender.put(packet)


# One queued packet: (rank, arrival time in ns, flow ID, transmission ID, packet). The heap pops
# the smallest tuple first. Rank 0 is a RoCE control packet, rank 1 anything else. The last three
# keys break ties, and no two packets share a transmission ID.
type _Entry = tuple[int, int, Hashable, int, Packet]
_by_place = attrgetter("place")


class _TransmitQueue:
    """Serve RoCE feedback first, then senders and the queued traffic in turn.

    This is `host.tx`, the sending side of the card.
    """

    def __init__(self, host: Host) -> None:
        self.host = host

        # The transmit queue: a heap of ready packets.
        self._waiting: list[_Entry] = []

        # The round of RoCE senders. `_places` hands out places, `_ready` holds
        # the senders that wait for a turn now, and `_next` is the place from
        # which the round goes on.
        self._places = count()
        self._ready: list[RoCEPacketGenerator] = []  # In registration order.
        self._next = 0

        # The nanosecond at which the last bit of the current packet has left.
        self._free_ns = 0

        # One finished event, returned by `put` so that a process can yield it.
        self._accepted = processed(host.env)

        # The pending service event, the card's next decision. At most one.
        self._choice: ScheduledEvent | None = None

    def register(self, sender: RoCEPacketGenerator) -> int:
        """Give a sender its permanent place in the host's generator order."""

        # A frame that exceeds the whole credit pool could never leave.
        credit = self.host.credit
        if credit and credit.units(sender.frame_bytes) > credit.initial_credits:
            raise ValueError("Even the initial credits cannot cover this frame.")
        return next(self._places)

    def set_waiting(self, sender: RoCEPacketGenerator) -> None:
        """Update the round only when a sender joins or leaves it.

        `sender.waiting` says which of the two it is. The card thus never looks
        at senders that are idle, pacing or finished. The caller then calls
        `reconsider`, unless the card is choosing right now.
        """

        # `_ready` stays sorted by place, so a binary search finds the spot.
        index = bisect_left(self._ready, sender.place, key=_by_place)
        if sender.waiting:
            self._ready.insert(index, sender)
        else:
            self._ready.pop(index)

    def assign_uid(self, packet: Packet) -> int:
        """Number an attempt once, even if a source tap sees it first.

        A tap, such as a trace recorder, stands before the queue and wants the
        ID that the card would otherwise only assign in `put`.
        """
        if packet.uid is None:
            packet.uid = self.host.next_packet_id()
        return packet.uid

    def _spray(self, packet: Packet, now: int) -> None:
        """Commit this attempt's path when the packet becomes ready, in ns."""
        spray = self.host.spray_feedback.get(packet.flow_id)
        if spray is not None:
            packet.spray_value, packet.spray_index = spray.choose(now)

    def put(self, packet: Packet) -> simpy.Event:
        """Join the queue at the current time, even if echoing an old timestamp."""
        host = self.host

        # A packet that exceeds the whole credit pool could never leave.
        credit = host.credit
        if credit and credit.units(packet.size) > credit.initial_credits:
            raise ValueError("Even the initial credits cannot cover this packet.")
        now = to_ns(host.env.now)

        # For a flow that avoids congested paths, the path is chosen here, with
        # the marks that have arrived by now.
        if host.spray_feedback:
            self._spray(packet, now)

        # Only RoCE feedback goes before data and TCP ACKs (Days' scalar/source.rs).
        rank = 0 if packet.is_roce_control else 1
        entry = (rank, now, packet.flow_id, self.assign_uid(packet), packet)
        heappush(self._waiting, entry)

        # With credits the new packet may become the winner, and whether the
        # winner fits decides if the card can send at all: look again.
        if credit:
            self.reconsider(now)
        elif self._choice is None and (not host._paused or self._open(packet)):
            # This packet alone guarantees there is work for the card.
            self._schedule(now)
        return self._accepted

    def _open(self, packet: Packet) -> bool:
        """Say whether a queued packet's priority is not paused."""

        # The priority is the flow ID unless PFC brings its own function.
        host = self.host
        priority = packet.flow_id
        if host.pfc and host.pfc.priority:
            priority = host.pfc.priority(packet)
        return priority not in host._paused

    def _choose(self) -> int | _Entry | None:
        """Preview an index in the ready list or the first eligible queued packet.

        An int is the index of a sender in `_ready`, a tuple an entry of the
        transmit queue, and None means that everything is paused or nothing
        wants to send. Nothing changes here: only `_serve` takes the winner.
        """

        # The queue offers one packet, its first one.
        head = self._waiting[0] if self._waiting else None
        if head is not None and self.host._paused and not self._open(head[4]):
            # Skip paused priorities without changing their original queue order.
            head = min((row for row in self._waiting if self._open(row[4])), default=None)

        # A control packet (rank 0) goes before any sender's turn.
        if not self._ready or (head is not None and head[0] == 0):
            return head

        # The shared queue takes the last place in the round (Days' card.rs).
        # Go once around, from the first place at or after `_next`. The index
        # `count`, one past the senders, stands for the queue.
        start = bisect_left(self._ready, self._next, key=_by_place)
        count = len(self._ready)
        if not self.host._paused:
            # No priorities to skip. After the queue, wrap to the first sender.
            if start < count:
                return start
            return head if head is not None else 0

        for offset in range(count + 1):
            index = (start + offset) % (count + 1)
            if index == count:
                if head is not None:
                    return head
            elif self._ready[index].priority not in self.host._paused:
                return index
        return None

    def reconsider(self, now: int | None = None) -> None:
        """Keep one service event only if the winner has enough credit.

        Call this after anything that can change whether the card has something
        to send: a sender joining or leaving, a PAUSE or RESUME, new credits.
        Reuse the current time in ns when the caller already has it.
        """
        host = self.host

        # Flow control can block everything, so find out who would win.
        if host.credit or host._paused:
            choice = self._choose()
            eligible = choice is not None
            if host.credit and choice is not None:
                if isinstance(choice, tuple):
                    size = choice[4].size
                else:
                    size = self._ready[choice].frame_bytes

                # The card waits for the winner's credit. It does not send a
                # smaller packet in its place, which could starve a large one.
                # Each whole credit covers unit_bytes of this frame.
                eligible = size <= host.available_credits * host.credit.unit_bytes
        else:
            # Everyone can send. Choose just once, after all arrivals and timers.
            eligible = bool(self._ready or self._waiting)

        # Cancel a decision that could send nothing, or ask for one.
        if not eligible:
            if self._choice is not None:
                self._choice.cancel()
                self._choice = None
        elif self._choice is None:
            self._schedule(to_ns(host.env.now) if now is None else now)

    def _schedule(self, now: int) -> None:
        """The card can start once the current frame clears the link.

        `now` and the start time are in ns. The event only fixes when to decide,
        not who wins: that is settled when it runs.
        """
        host = self.host
        start = max(now, self._free_ns)

        # SERVICE is the last phase of a nanosecond.
        self._choice = call_at(host.env, start, self._serve, start, SERVICE, host.origin.draw())

    def _serve(self, start: int) -> None:
        """Wait for arrivals and timers, then spend credit only on the winner.

        This is the card's decision, at nanosecond `start`: take the winner off
        the queue or the round and put it onto the link.
        """
        host = self.host
        self._choice = None

        # Without senders and pauses the winner is simply the head of the queue.
        choice = self._choose() if self._ready or host._paused else self._waiting[0]
        assert choice is not None

        # Convert frame bytes to link bits and round up for each transmission.
        if isinstance(choice, tuple):
            # A queued packet. After a pause it need not be the heap's head, and
            # removing from the middle means rebuilding the heap.
            if choice is self._waiting[0]:
                heappop(self._waiting)
            else:
                self._waiting.remove(choice)
                heapify(self._waiting)
            packet = choice[4]
            self._free_ns = start + serialization_ns(packet.size, host.rate)

            # The queue had the last place, so the round starts over.
            if choice[0] == 1:  # Feedback leaves the round where it was.
                self._next = 0
            elif packet.kind.startswith("swift_") or packet.kind == "roce_selective_ack":
                # A reply for Swift or NSCC says how long it waited at this host for its
                # turn: from its creation when the data arrived (`packet.time`)
                # to now, when the card starts to send it, in ns. The sender
                # leaves this wait out of the fabric delay. The time to send the
                # reply itself still counts, so the stamp is taken at the start.
                packet.turnaround_ns = start - to_ns(packet.time)
            elif packet.kind.startswith("falcon_"):
                # Falcon counts from the last arrival, which can be earlier than the reply.
                assert packet.turnaround_ns is not None
                packet.turnaround_ns += start - to_ns(packet.time)
        else:
            # A sender's turn: move the round past it, then let it build the
            # frame. It learns when the card is free again, and may leave the
            # round or stay in it.
            sender = self._ready[choice]
            self._next = sender.place + 1
            self._free_ns = start + serialization_ns(sender.frame_bytes, host.rate)
            packet = sender.next_frame(self._free_ns)

            # A RoCE frame never waits in the queue, so its path is chosen now.
            if host.spray_feedback:
                self._spray(packet, start)

        # Credits are spent when transmission starts.
        if host.credit:
            host.available_credits -= host.credit.units(packet.size)

        # The next switch uses `upstream` to pause this card or return credits.
        setattr(packet, "upstream", host)

        # The chosen packet will finish even if the card is paused, so it is
        # certain to leave at `_free_ns`.
        host.packets_sent += 1
        out = host.out

        # Choose how it gets to `out`. The short way books the arrival at the
        # far end of the wire now, and needs every one of the following.
        if (
            # The next component is a plain wire, not a tap or another element,
            # which would expect the packet at `_free_ns`.
            type(out) is Wire
            # The wire is this card's own link: it was given the host's origin,
            # so no other sender feeds it.
            and out.origin is host.origin
            # Its delay is a positive number, with no loss and no debug output.
            and out.fixed_ns
        ):
            out.carry(packet, self._free_ns)
        else:
            # Ordinary way: an event hands the packet over when its last bit
            # has left.
            call_at(host.env, self._free_ns, out.put, packet, key=host.origin.draw())

        # The card plans its next decision for the time when the last bit has left.
        if self._waiting or self._ready:
            self.reconsider(start)
