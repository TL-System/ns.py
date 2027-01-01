"""How do I write a scheduler of my own? Shortest packet first, in ten lines.

    packets of 1500, 500, 1000 and 100 bytes --> scheduler (8 Mbit/s) --> sink

A scheduler is a subclass that says how a packet joins the queue (`_enqueue`) and which
one goes next (`_dequeue`). The base class does all the rest: it sends, counts, and
handles limits, marks and pauses.

At 8 Mbit/s a byte takes 1 us, so the packets need 1.5, 0.5, 1.0 and 0.1 ms. All arrive
at once. In order of arrival they are done at 1.5, 2.0, 3.0 and 3.1 ms, 2.4 ms on
average. Shortest first, the small packets do not wait for the large ones: 0.1, 0.6,
1.6 and 3.1 ms, 1.35 ms on average. The last packet is done at the same time.

Output:

    FIFOServer: average 2.40 ms
      1500 bytes at 1.5 ms
       500 bytes at 2.0 ms
      1000 bytes at 3.0 ms
       100 bytes at 3.1 ms
    ShortestFirst: average 1.35 ms
       100 bytes at 0.1 ms
       500 bytes at 0.6 ms
      1000 bytes at 1.6 ms
      1500 bytes at 3.1 ms

    uv run python examples/own_scheduler.py
"""

from heapq import heappush
from itertools import count
from statistics import mean
from typing import Any

import simpy

from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.scheduler.fifo import FIFOServer


class ShortestFirst(FIFOServer):
    """Send the shortest waiting packet, and the oldest one among equals."""

    def __init__(self, env: simpy.Environment, rate: float, **options: Any) -> None:
        super().__init__(env, rate, **options)
        self._heap: list[Any] = []
        self._arrivals = count()

    def _enqueue(self, packet: Packet, class_id: Any, now: int) -> None:
        heappush(self._heap, (packet.size, next(self._arrivals), (class_id, packet)))

    def _dequeue(self, peek: bool = False) -> Any:
        return self._from_heap(self._heap, peek)


def main() -> None:
    for discipline in (FIFOServer, ShortestFirst):
        env = simpy.Environment()
        server = discipline(env, 8e6)
        server.out = sink = PacketSink(env)
        for number, size in enumerate((1500, 500, 1000, 100)):
            server.put(Packet(env.now, size, number))
        env.run()

        done = [t * 1e3 for t in sink.arrivals[0]]
        print(f"{discipline.__name__}: average {mean(done):.2f} ms")
        for size, time in zip(sink.packet_sizes[0], done, strict=True):
            print(f"  {size:4} bytes at {time:.1f} ms")


if __name__ == "__main__":
    main()
