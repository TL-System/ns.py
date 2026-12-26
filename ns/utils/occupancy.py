"""Resident packet and byte counts for ports and schedulers."""


class Occupancy:
    """Count resident packets and bytes through service.

    For admission, departures in the arrival's nanosecond still count.
    """

    def __init__(self) -> None:
        self._packets = 0
        self._bytes = 0.0
        self._last_departure: int | None = None
        self._departed_packets = 0
        self._departed_bytes = 0.0

    @property
    def packet_count(self) -> int:
        return self._packets

    @property
    def byte_size(self) -> float:
        return self._bytes

    def admit(self, size: float) -> None:
        """Count an accepted packet, including one entering service immediately."""
        self._packets += 1
        self._bytes += size

    def depart(self, size: float, now: int) -> None:
        """Release a packet, remembering only departures at this instant."""
        self._packets -= 1
        # Clear any rounding residue from fractional byte sizes on drain.
        self._bytes = self._bytes - size if self._packets else 0.0
        if now == self._last_departure:
            self._departed_packets += 1
            self._departed_bytes += size
        else:
            self._last_departure = now
            self._departed_packets = 1
            self._departed_bytes = size

    def packets_for_arrival(self, now: int) -> int:
        if now == self._last_departure:
            return self._packets + self._departed_packets
        return self._packets

    def bytes_for_arrival(self, now: int) -> float:
        if now == self._last_departure:
            return self._bytes + self._departed_bytes
        return self._bytes
