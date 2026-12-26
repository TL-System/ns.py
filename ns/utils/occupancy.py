"""Resident packet and byte counts for ports and schedulers."""


class Occupancy:
    """Track admitted packets through service until their actual departure.

    Readers use ``packets`` and ``bytes`` directly. Admission uses ``for_arrival``
    before adding the new packet. Match each admission with one departure of
    the same size in bytes, in simulation time order. Times are nanoseconds.
    """

    def __init__(self) -> None:
        self.packets = 0
        self.bytes = 0.0
        self._last_departure: int | None = None
        self._departed_packets = 0
        self._departed_bytes = 0.0

    def admit(self, size: float) -> None:
        """Count an accepted packet, including one entering service immediately."""
        self.packets += 1
        self.bytes += size

    def depart(self, size: float, now: int) -> None:
        """Release a packet, remembering only departures at this instant."""
        self.packets -= 1
        # Clear any rounding residue from fractional byte sizes on drain.
        self.bytes = self.bytes - size if self.packets else 0.0
        if now == self._last_departure:
            self._departed_packets += 1
            self._departed_bytes += size
        else:
            self._last_departure = now
            self._departed_packets = 1
            self._departed_bytes = size

    def packets_for_arrival(self, now: int) -> int:
        if now == self._last_departure:
            return self.packets + self._departed_packets
        return self.packets

    def bytes_for_arrival(self, now: int) -> float:
        if now == self._last_departure:
            return self.bytes + self._departed_bytes
        return self.bytes

    def for_arrival(self, now: int) -> tuple[int, float]:
        """Count same-time departures as resident regardless of event order."""
        return self.packets_for_arrival(now), self.bytes_for_arrival(now)
