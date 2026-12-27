"""Resident packet and byte counts for ports and schedulers.

A packet that arrives when a buffer is full is dropped. Suppose another packet
leaves in the very same nanosecond. Whether there is room would then depend on
which of the two events happens to run first. To settle it, a packet that
departs in the nanosecond of an arrival still takes up its space for that
arrival. So besides what is inside, `Occupancy` remembers what left in the most
recent nanosecond in which anything left.
"""


class Occupancy:
    """Count resident packets and bytes through service.

    A resident packet has been admitted and has not yet departed, whether it is
    waiting or being sent.

    For admission, departures in the arrival's nanosecond still count.
    """

    def __init__(self) -> None:
        # What is inside now.
        self._packets = 0
        self._bytes = 0.0

        # The nanosecond of the latest departure, and what left during it.
        self._last_departure: int | None = None
        self._departed_packets = 0
        self._departed_bytes = 0.0

    @property
    def packet_count(self) -> int:
        """How many packets are resident."""
        return self._packets

    @property
    def byte_size(self) -> float:
        """How many bytes are resident."""
        return self._bytes

    def admit(self, size: float) -> None:
        """Count an accepted packet, including one entering service immediately.

        `size` is in bytes.
        """
        self._packets += 1
        self._bytes += size

    def depart(self, size: float, now: int) -> None:
        """Release a packet, remembering only departures at this instant.

        `size` is in bytes and `now` in nanoseconds.
        """
        self._packets -= 1
        # Clear any rounding residue from fractional byte sizes on drain.
        self._bytes = self._bytes - size if self._packets else 0.0

        # Add to the tally of this nanosecond, or start the tally of a new one.
        if now == self._last_departure:
            self._departed_packets += 1
            self._departed_bytes += size
        else:
            self._last_departure = now
            self._departed_packets = 1
            self._departed_bytes = size

    def packets_for_arrival(self, now: int) -> int:
        """The packets that an arrival at nanosecond `now` finds in the buffer."""
        if now == self._last_departure:
            return self._packets + self._departed_packets
        return self._packets

    def bytes_for_arrival(self, now: int) -> float:
        """The bytes that an arrival at nanosecond `now` finds in the buffer."""
        if now == self._last_departure:
            return self._bytes + self._departed_bytes
        return self._bytes
