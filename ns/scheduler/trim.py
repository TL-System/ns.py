"""Packet trimming after Ultra Ethernet 1.1 (section 4.1).

A switch without room for a data packet normally drops it, and the sender finds
out only after a timeout. With trimming, the switch cuts the packet down to its
headers and sends these on, ahead of all data. The receiver reads in them which
packet is missing and asks for it at once, so a loss costs about one round trip.

    arrival
       |
       |-- control packet, or trimmed before ------------+
       |                                                 v
       |-- data --> [ data queue ]             [ high queue ] --> goes first
                          | full                         ^
                          +--> trim to `size` bytes -----+
                          |                              | full
                          +--> not trimmable: drop       +--> drop

Every output of a switch gets a second queue, the high queue. It holds trimmed
packets and all packets without data (ACKs, NACKs and congestion notifications)
in the order of their arrival. The discipline of the port, such as FIFO or DRR,
chooses among data only when the high queue is empty. A packet being sent is
never interrupted.

Only data of `SelectiveRoCE` is trimmed, since only its receiver answers a
trimmed packet with a NACK. All other data is dropped as before.
"""

from collections import deque
from dataclasses import dataclass
from enum import Enum

from ns.packet.packet import Packet
from ns.utils.occupancy import Occupancy


class TrafficClass(Enum):
    """The class of trimmed and control packets, for `scheduler.size(HIGH)`."""

    HIGH = "high"


HIGH = TrafficClass.HIGH

# The smallest Ethernet frame. It has room for Ethernet, IPv4 and the headers that name the packet.
MIN_SIZE = 64


@dataclass(frozen=True)
class Trim:
    """The sizes of trimming, the same for every output of a network.

    All limits count waiting bytes, with the arriving packet and without the one being sent.

    Parameters
    ----------
    capacity: int
        most bytes that the high queue holds when a trimmed packet joins it. One
        bandwidth-delay product is the recommended value.
    size: int
        bytes of a trimmed packet on the wire, at least 64 (the default).
    control_capacity: int or None
        most bytes that the high queue holds when a control packet joins it. None (the default)
        means `capacity`. A larger value protects control packets from too many trimmed ones.
    """

    capacity: int
    size: int = MIN_SIZE
    control_capacity: int | None = None

    def __post_init__(self) -> None:
        if self.control_capacity is None:
            object.__setattr__(self, "control_capacity", self.capacity)
        for value in (self.capacity, self.size, self.control_capacity):
            if type(value) is not int:
                raise ValueError("Trimming needs whole byte counts.")
        assert self.control_capacity is not None
        if self.size < MIN_SIZE:
            raise ValueError(f"Trimming needs a size of at least {MIN_SIZE} bytes.")
        if self.capacity < self.size:
            raise ValueError("Trimming needs a capacity of at least one trimmed packet.")
        if not self.capacity <= self.control_capacity < 1 << 64:
            raise ValueError("Trimming needs a control_capacity from capacity to 2**64 - 1.")


class HighQueue(Occupancy):
    """The trimmed and control packets that wait at one output, first in, first out."""

    def __init__(self, trim: Trim) -> None:
        super().__init__()
        self.trim = trim
        self.packets: deque[Packet] = deque()

    def admit_packet(self, packet: Packet, now: int) -> bool:
        """Keep a packet if it fits as a whole. `now` is in ns.

        Section 4.1 compares the bytes before the packet with a threshold. Every queue of ns.py
        instead compares the bytes with the packet, so that a limit is never exceeded.
        """
        if packet.trimmed:
            limit = self.trim.capacity
        else:
            assert self.trim.control_capacity is not None
            limit = self.trim.control_capacity
            if packet.size > limit:
                raise ValueError("A control packet would not fit into an empty high queue.")
        if self.bytes_for_arrival(now) + packet.size > limit:
            return False
        self.packets.append(packet)
        self.admit(packet.size)
        return True
