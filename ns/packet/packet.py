"""
A very simple class that represents a packet.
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
        an identifier for the packet
    src, dst: int
        identifiers for the source and destination
    flow_id: int or str
        an integer or string that can be used to identify a flow
    """

    # Days' packet kind. Ordinary sources keep the default.
    kind: str = "data"
    # Switches append to HPCC data. Its reply carries the same immutable stamps.
    hops: tuple[Hop, ...] = ()
    int_bytes: int = 0
    acknowledged_bytes: int | None = None

    @property
    def is_roce_control(self) -> bool:
        """RoCE replies and CNPs go ahead of the shared data and TCP queue."""
        return self.kind in {
            "roce_ack",
            "roce_nack",
            "roce_selective_ack",
            "dcqcn_cnp",
            "hpcc_ack",
            "hpcc_nack",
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
        self.time = time
        # TCP and RoCE receivers echo the send time of this attempt.
        self.sent_time: float | None = None
        self.size = size
        self.packet_id = packet_id
        self.realtime = realtime
        self.src = src
        self.dst = dst
        self.flow_id = flow_id
        self.payload = payload
        self.color = None  # String color used by two-rate shaping and TrTCM.
        self.prio = {}  # used by the Static Priority scheduler
        self.ack: int | None = None  # Cumulative byte frontier for TCP and RoCE.
        # Number of this transmission within a run, which a Host sets if it is None.
        self.uid: int | None = None
        # ECN: the sender supports it, a queue marked the packet, the receiver echoes a mark.
        self.ect = self.ce = self.ece = False
        # Latest wire-entry time, retained as diagnostic metadata for compatibility.
        # Wire keeps its actual propagation clock locally so sharing this packet
        # across two paths cannot overwrite either path's timing state.
        self.current_time: float = 0
        self.perhop_time = {}  # per-port arrival times in simulation seconds

    def __repr__(self) -> str:
        return f"id: {self.packet_id}, src: {self.src}, time: {self.time}, size: {self.size}"
