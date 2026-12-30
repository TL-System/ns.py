"""
A very simple class that represents a packet.

A packet is one object that travels through the simulation: sources create it,
ports and wires pass it on, and a sink reads it. It is mostly a record. Elements
on the way may write into it, for example a mark that says "a queue was long".
"""

from collections.abc import Hashable
from typing import Any

from ns.flow.hpcc import Hop


class Packet:
    """
    Packets in ns.py are generally created by packet generators, and will run
    through a queue at an output port.

    Key fields include: generation time, size, flow_id, packet id, source, and
    destination. The optional payload is opaque to link elements: the size
    (in bytes) field determines transmission time, irrespective of that payload.

    We use a float to represent the size of the packet in bytes so that we can
    compare to ideal M/M/1 queues.

    Parameters
    ----------
    time: float
        the time when the packet is generated. For TCP data packets, transport
        code treats this as the original first-transmit timestamp used by sinks
        for end-to-end latency accounting. Retransmit-attempt timing belongs to
        sender-owned state, not to later mutation of this field.
    size: float
        the size of the packet in bytes
    packet_id: int
        an identifier for the packet. TCP and RoCE data use the offset of their
        first byte in the flow's byte stream.
    realtime: float
        the wall-clock time in seconds at which a proxy read the data from a real
        socket. Defaults to 0.
    src, dst: int
        identifiers for the source and destination. Default to "source" and
        "destination".
    flow_id: int or str
        an integer or string that can be used to identify a flow. Defaults to 0.
    payload: any
        the data carried, if any. Defaults to None.
    """

    # Days' packet kind, which tells what the packet is for. Ordinary sources
    # keep the default. RoCE data, replies and CNPs set their own.
    kind: str = "data"

    # A sprayed packet and its reply carry the same path number to every switch.
    spray_index: int | None = None

    # With ecmp or feedback, replies echo the data packet's entropy value. Several
    # values can choose the same path, so the index alone cannot identify it.
    spray_value: int | None = None

    # The IPv6 flow label, which switches hash for a flow from `Network.route_by_label`.
    # A reply has the label of the packet that it answers.
    flow_label: int | None = None

    # The blocks of data beyond a gap that a `SackSink` reports, as (first byte, end) pairs.
    sack_blocks: tuple[tuple[int, int], ...] = ()

    # In-band network telemetry (INT) for HPCC: each switch writes a "stamp"
    # about its output queue into the packet. Switches append to HPCC data. Its
    # reply carries the same immutable stamps.
    hops: tuple[Hop, ...] = ()

    # The bytes of `size` reserved for those stamps, on top of the payload.
    int_bytes: int = 0

    # Whether a switch may cut this packet down to its headers instead of dropping it
    # (`ns.scheduler.trim`), and whether one has: 0 is no, 1 at some switch, 2 at the last one before
    # the receiver.
    trimmable = False
    trimmed = 0

    # Whether a RoCE sender sent this data before. The reply repeats the flag.
    retransmission = False

    # What a Falcon sender asks for: an ACK at once, and an extended one (the bits AR and ER).
    ack_request = False
    eack_request = False

    # Swift replies report the buffer fill at data arrival. The card adds
    # the time spent waiting for a turn once it chooses the reply, also for NSCC and Falcon.
    rx_level: int = 0  # Smoothed fill, from 0 to 31.
    turnaround_ns: int | None = None

    @property
    def is_roce_control(self) -> bool:
        """RoCE replies and CNPs go ahead of the shared data and TCP queue.

        An ACK says which bytes arrived, a NACK that some are missing, and a CNP
        (congestion notification packet) asks a DCQCN sender to slow down.
        """
        return self.kind in {
            "roce_ack",
            "roce_nack",
            "roce_selective_ack",
            "roce_nscc_ack",
            "roce_selective_nack",
            "dcqcn_cnp",
            "hpcc_ack",
            "hpcc_nack",
            "swift_ack",
            "swift_nack",
            "swift_resource_nack",
            "falcon_ack",
            "falcon_eack",
            "falcon_nack",
        }

    def __init__(
        self,
        time: float,
        size: float,
        packet_id: int,
        realtime: float = 0,
        src: Hashable = "source",
        dst: Hashable = "destination",
        flow_id: Hashable = 0,
        payload: Any = None,
    ) -> None:
        # When the packet was generated, in seconds of simulation time.
        self.time = time

        # When this attempt was sent, in seconds. It differs from `time` for a
        # TCP retransmission. TCP and RoCE receivers echo the send time of this
        # attempt.
        self.sent_time: float | None = None

        # What the packet is: size in bytes, identity and where it belongs.
        self.size = size
        self.packet_id = packet_id
        self.realtime = realtime
        self.src = src
        self.dst = dst
        self.flow_id = flow_id
        self.payload = payload

        # What meters and schedulers may attach.
        self.color = None  # String color used by two-rate shaping and TrTCM.
        self.prio = {}  # Each `SPServer` notes its priority here, by its element ID.

        # In a reply: every byte before this offset has arrived ("cumulative").
        self.ack: int | None = None  # Cumulative byte frontier for TCP and RoCE.

        # Number of this transmission within a run, which a Host sets if it is None.
        # A retransmission keeps its `packet_id` but gets a new `uid`.
        self.uid: int | None = None

        # ECN, explicit congestion notification, lets a queue report congestion
        # without dropping. `ect`: the sender supports it. `ce`: a queue marked
        # the packet. `ece`: the receiver echoes a mark in its reply.
        self.ect = self.ce = self.ece = False

        # Latest wire-entry time, retained as diagnostic metadata for compatibility.
        # Wire keeps its actual propagation clock locally so sharing this packet
        # across two paths cannot overwrite either path's timing state.
        self.current_time: float = 0

        self.perhop_time = {}  # per-port arrival times in simulation seconds

    def echo_spray(self, packet: Packet) -> None:
        """Take the path and entropy value of the attempt that caused this reply."""
        # Leave the class defaults in place for ordinary traffic.
        if packet.spray_index is not None:
            self.spray_index = packet.spray_index
        if packet.spray_value is not None:
            self.spray_value = packet.spray_value

    def __repr__(self) -> str:
        return f"id: {self.packet_id}, src: {self.src}, time: {self.time}, size: {self.size}"
