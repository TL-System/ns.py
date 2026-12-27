"""Packet observations at the boundaries between network elements."""

import csv
from collections.abc import Callable, Hashable, Iterable, Sequence
from dataclasses import dataclass, field
from operator import itemgetter
from pathlib import Path
from typing import Any, Literal

import simpy

from ns.packet.packet import Packet
from ns.utils.schedule import to_ns

_ID_HINT = (
    "Use a shared Host transmit queue to number attempts across "
    "ConstantSource, DistPacketGenerator and TCP flows."
)


def _payload(packet: Packet) -> int:
    """Keep local packet IDs for scripts that do not use a host."""
    return packet.packet_id if packet.uid is None else packet.uid


@dataclass
class Tap:
    """A put() that observes traffic and returns the downstream result."""

    put: Callable[..., Any]


@dataclass
class _Record:
    flow: Hashable
    size: float
    kind: str = "data"
    route: list[int] = field(default_factory=list)
    hop: int = 0
    marked: bool = False


class Recorder:
    """Collect observations in memory, with a unique packet ID per attempt.

    For a single link connect the sender's output to
    ``rec.departure(wire, link=0, source=0, target=1)`` and the wire's output
    to ``rec.arrival(sink, link=0, node=1, disposition="delivered")``.
    Use a source tap too for the complete route of a dropped or queued packet.
    Tap only events of interest. No tap schedules an event.
    """

    def __init__(self, env: simpy.Environment) -> None:
        self.env = env
        self.departures: list[tuple[int, int, int, int, int]] = []
        self.arrivals: list[tuple[int, int, str, int, int]] = []
        self.packets: dict[int, _Record] = {}

    def _observe(self, packet: Packet, link: int | None = None) -> _Record:
        payload = _payload(packet)
        if payload not in self.packets:
            size = int(packet.size) if packet.size.is_integer() else packet.size
            self.packets[payload] = _Record(packet.flow_id, size, packet.kind)
        record = self.packets[payload]
        if record.flow != packet.flow_id:
            raise ValueError(
                f"Packet ID {payload} is shared by multiple flows. {_ID_HINT}"
            )
        if link is not None and len(record.route) == record.hop:
            record.route.append(link)
        # Days keeps the RoCE echo in its ACK header, separate from the CE bit.
        record.marked |= packet.ce or (packet.ece and not packet.is_roce_control)
        return record

    def source(
        self,
        out: Any = None,
        *,
        route: Sequence[int],
        kind: str | None = None,
    ) -> Tap:
        """Record a route at creation. Omit out for a card-built frame."""
        assign_uid = getattr(out, "assign_uid", None)

        def put(packet: Packet, **kwargs: Any) -> Any:
            if assign_uid is not None:
                assign_uid(packet)
            payload = _payload(packet)
            if payload in self.packets:
                raise ValueError(f"Packet ID {payload} was reused. {_ID_HINT}")
            record = self._observe(packet)
            if kind is not None:
                record.kind = kind
            record.route = list(route)
            if out is not None:
                return out.put(packet, **kwargs)

        return Tap(put)

    def departure(self, out: Any, *, link: int, source: int, target: int) -> Tap:
        """Record the end of serialization, just before propagation begins."""

        def put(packet: Packet, **kwargs: Any) -> Any:
            self._observe(packet, link)
            self.departures.append(
                (_payload(packet), to_ns(self.env.now), link, source, target)
            )
            return out.put(packet, **kwargs)

        return Tap(put)

    def arrival(
        self,
        out: Any,
        *,
        link: int,
        node: int,
        disposition: Literal["delivered", "feedback"] | None = None,
    ) -> Tap:
        """Record admission from the downstream put() result.

        None means the packet was dropped. Any other result means admission.
        At an endpoint, specify "delivered" or "feedback" for the arrival.
        """

        def put(packet: Packet, **kwargs: Any) -> Any:
            payload, now = _payload(packet), to_ns(self.env.now)
            # Reserve this row before put() can cause a synchronous reply.
            index = len(self.arrivals)
            self.arrivals.append((payload, now, disposition or "admitted", node, link))
            record = self._observe(packet, link)
            record.hop += 1
            result = out.put(packet, **kwargs)
            if disposition is None and result is None:
                self.arrivals[index] = (payload, now, "dropped", node, link)
            # A queue may set the congestion mark during admission.
            record.marked |= packet.ce
            return result

        return Tap(put)

    def write(self, directory: str | Path) -> None:
        """Write the three Days packet files for all events processed so far."""
        folder = Path(directory)
        folder.mkdir(parents=True, exist_ok=True)

        def write_csv(name: str, header: str, rows: Iterable[Sequence[object]]) -> None:
            with (folder / name).open("w", encoding="utf-8", newline="") as file:
                writer = csv.writer(file, lineterminator="\n")
                writer.writerow(header.split())
                writer.writerows(rows)

        # A single sender cannot finish two transmissions in one nanosecond.
        write_csv(
            "departures.csv",
            "payload time_ns link source target",
            sorted(self.departures, key=itemgetter(1, 3)),
        )
        write_csv(
            "arrivals.csv", "payload time_ns disposition node link", self.arrivals
        )
        write_csv(
            "packets.csv",
            "payload flow kind size_bytes route hop ecn_marked",
            (
                (
                    payload,
                    p.flow,
                    p.kind,
                    p.size,
                    ";".join(map(str, p.route)),
                    p.hop,
                    int(p.marked),
                )
                for payload, p in sorted(self.packets.items())
            ),
        )
