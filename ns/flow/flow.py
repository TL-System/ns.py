"""A dataclass for keeping track of all the properties of a network flow.

A flow is a stream of data from one host to another: who sends to whom, how much, when, and how the
application produces the data. A `Flow` holds no network behavior. Topology helpers choose its
path, and a sender such as the TCP sender in `ns/packet/tcp_generator.py` reads it.

An application is either a bulk transfer, whose data all exists from the beginning (a file), or a
streaming one, whose data appears a piece at a time (video or a game).
"""

import math
from collections.abc import Callable, Hashable, Sequence
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any

# Without a `Host`, the ACKs of TCP flow `fid` travel as flow `fid + ACK_ID_OFFSET`, so that switches
# can send them another way than the data.
ACK_ID_OFFSET = 10000


class AppType(Enum):
    """The kind of application. The methods of `Flow` only ask whether it is a bulk transfer."""

    BULK_TRANSFER = auto()
    VIDEO = auto()
    GAME = auto()


@dataclass
class Flow:
    """A dataclass for keeping track of all the properties of a network flow."""

    # Numeric flow ID. The ACKs of a TCP flow use fid + ACK_ID_OFFSET, unless the sender is on a
    # `Host`, where they keep fid.
    fid: int

    # The source and destination elements.
    src: Hashable
    dst: Hashable

    # Flow size in bytes. None means no limit.
    size: float | None = None

    # When the flow starts and finishes, in seconds of simulation time.
    start_time: float | None = None
    finish_time: float | None = None

    # The application's writes: each call of `arrival_dist` returns the seconds until the next
    # one, and each call of `size_dist` its size in bytes.
    arrival_dist: Callable[[], float] | None = None
    size_dist: Callable[[], float] | None = None

    # The sender and the receiver of this flow. User-supplied components are joined through their
    # duck-typed out/put links: any object with those members will do.
    pkt_gen: Any = None
    pkt_sink: Any = None

    # The elements the flow passes through, and the kind of application.
    path: Sequence[Hashable] | None = None
    typ: AppType = AppType.BULK_TRANSFER

    # State of `next_send_buffer`: the time in seconds of the latest write it has counted, the
    # time of the next one if already drawn, and the bytes counted so far.
    last_arrival: float = 0
    _next_arrival: float | None = field(default=None, init=False, repr=False)
    _generated_bytes: float = field(default=0, init=False, repr=False)

    def __repr__(self) -> str:
        return f"Flow {self.fid} on {self.path}"

    def init_send_buffer(self) -> float | None:
        """Return the bytes ready to send at the start of the flow.

        Bulk data is ready immediately; streaming data arrives over time. For bulk data with no
        size limit the result is ``None``, which stands for "unlimited". Streaming helpers (this
        method and `next_send_buffer`) are optional; TCP senders maintain their own application
        clock.
        """
        if self.typ == AppType.BULK_TRANSFER:
            return self.size
        else:
            return 0

    def next_send_buffer(self, current_time: float) -> float:
        """Return newly available streaming bytes through current_time, in seconds.

        Nothing runs in the background. Each call ("poll") catches up on the writes that fell due
        since the previous one. Retain the next arrival across polls, include arrivals exactly at
        the poll time, and exclude arrivals at finish_time. Positive intervals keep this
        synchronous catch-up loop advancing. A finite size caps total bytes.
        """
        # A bulk transfer has all its data from the start, so nothing is ever new.
        if self.typ == AppType.BULK_TRANSFER:
            return 0
        if self.arrival_dist is None or self.size_dist is None:
            raise ValueError("streaming flows require arrival and size distributions")

        # The two bounds, infinite if not given.
        limit = math.inf if self.size is None else self.size
        finish = math.inf if self.finish_time is None else self.finish_time

        new_bytes = 0
        while self._generated_bytes < limit:
            # Draw the time of the next write, unless an earlier poll has drawn it already.
            if self._next_arrival is None:
                interval = self.arrival_dist()
                if not math.isfinite(interval) or interval <= 0:
                    raise ValueError("application interval must be positive and finite.")

                # Count from the previous write, or from the start of the flow if that is later.
                anchor = max(self.last_arrival, self.start_time or 0)
                self._next_arrival = anchor + interval

                # A tiny interval added to a large time can round away to nothing.
                if self._next_arrival <= anchor:
                    raise ValueError("application interval does not advance time.")

            # Stop at a write that is still in the future, or past the end of the flow.
            if self._next_arrival > current_time or self._next_arrival >= finish:
                break

            # The size is drawn only once the write is due.
            packet_size = self.size_dist()
            if not math.isfinite(packet_size) or packet_size < 0:
                raise ValueError("application size must be finite and nonnegative.")

            # Both quantities are bytes; a short final arrival exhausts the budget.
            packet_size = min(packet_size, limit - self._generated_bytes)
            new_bytes += packet_size
            self._generated_bytes += packet_size

            # This write is used up, so the next pass draws a new one.
            self.last_arrival = self._next_arrival
            self._next_arrival = None

        return new_bytes
