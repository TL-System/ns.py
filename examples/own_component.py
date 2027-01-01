"""How do I write a component of my own? A link that fails for 3 ms, and a slow computer.

    source --> outage --> computer (0.8 ms per packet) --> sink

A component is any object with `put(packet)` and `out`. `Outage` acts inside `put`:
while the link is down it returns None, which says "dropped". Otherwise it passes the
packet on. `Computer` needs time for each packet, so it has a queue and a process.

The source sends packets 0 to 9, one per millisecond. The link is down from 2.5 ms to
5.5 ms, so packets 3, 4 and 5 are lost. Each other packet is ready 0.8 ms after it was
sent, and the next one comes later than that, so none has to wait.

Output:

    lost packets: 3 4 5
    ready at (ms): 0.8 1.8 2.8 6.8 7.8 8.8 9.8

    uv run python examples/own_component.py
"""

from collections.abc import Generator
from typing import Any

import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink


class Outage:
    """Pass packets on, but lose them between two times in seconds."""

    def __init__(self, env: simpy.Environment, start: float, end: float) -> None:
        self.env, self.start, self.end = env, start, end
        self.out: Any = None
        self.lost: list[int] = []

    def put(self, packet: Packet) -> Any:
        if self.start <= self.env.now < self.end:
            self.lost.append(packet.packet_id)
            return None  # None says: dropped.
        return self.out.put(packet)  # Say what the next component says.


class Computer:
    """Work on one packet at a time, in the order of arrival."""

    def __init__(self, env: simpy.Environment, seconds: float) -> None:
        self.env, self.seconds = env, seconds
        self.queue = simpy.Store(env)
        self.out: Any = None
        env.process(self.run())

    def put(self, packet: Packet) -> simpy.Event:
        return self.queue.put(packet)  # An event, and not None: accepted.

    def run(self) -> Generator[simpy.Event, Any]:
        while True:
            packet = yield self.queue.get()
            yield self.env.timeout(self.seconds)
            self.out.put(packet)


def main() -> None:
    env = simpy.Environment()
    source = DistPacketGenerator(env, "source", lambda: 1e-3, lambda: 1000, size=10_000)
    source.out = outage = Outage(env, 2.5e-3, 5.5e-3)
    outage.out = computer = Computer(env, 0.8e-3)
    computer.out = sink = PacketSink(env)
    env.run()

    print("lost packets:", *outage.lost)
    print("ready at (ms):", *(round(t * 1e3, 1) for t in sink.arrivals[0]))


if __name__ == "__main__":
    main()
