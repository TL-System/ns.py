"""A constant rate source into a slower link with a short queue: tail drop.

    ConstantSource --> host (8 Gbit/s) --> queue (2 Gbit/s, 3 may wait) --> sink

A constant rate source sends packets of one size, one every `interval`, and never
slows down. "Tail drop" means that a packet which arrives at a full queue is the
one thrown away. Nothing sends it again.

The link needs 4 µs for a 1000-byte packet. The source sends 20 packets, one
every 8, 4, 2 or 1 µs, that is at 1, 2, 4 or 8 Gbit/s. Up to 2 Gbit/s nothing is
lost. Above that the queue fills and then stays full. At 4 Gbit/s the link takes
one packet in two, so after the queue has filled every other one is dropped. At
8 Gbit/s it takes one in four. A packet that gets in has at most 2 waiting and
1 on the link ahead of it, so its delay is at most 1 µs on the host link, plus
3 * 4 µs for those three, plus 4 µs for itself: 17 µs.

The output shows, for each rate, the packets delivered and dropped, the longest
delay from creation to arrival, and which packets (numbered from 0) were dropped.

Output:

    Gbit/s  delivered  dropped  worst delay  dropped packets
         1         20        0         5 µs  none
         2         20        0         5 µs  none
         4         13        7        15 µs  6 8 10 12 14 16 18
         8          8       12        16 µs  4 6 7 8 10 11 12 14 15 16 18 19

    uv run python examples/constant_rate.py
"""

import simpy

from ns.host.host import Host
from ns.packet.constant import ConstantSource
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.scheduler.fifo import FIFOServer


class DropLog:
    """Pass packets to the queue and remember the ones that it refuses."""

    def __init__(self, queue: FIFOServer) -> None:
        self.queue = queue
        self.dropped: list[int] = []

    def put(self, packet: Packet) -> simpy.Event | None:
        admitted = self.queue.put(packet)
        if admitted is None:  # the queue was full
            self.dropped.append(packet.packet_id)
        return admitted


def run(interval: float) -> None:
    """Send 20 packets of 1000 bytes, one every `interval` seconds."""
    env = simpy.Environment()

    # The queue of the slow link, with at most 3 packets waiting.
    queue = FIFOServer(env, 2e9, waiting_limit=3)
    queue.out = sink = PacketSink(env)

    # A source belongs to a host, whose network card is faster than the link.
    host = Host(env, 8e9)
    host.out = log = DropLog(queue)
    ConstantSource(host, packet_size=1000, interval=interval, size=20_000)
    env.run()

    # Bytes to bits, then per second to Gbit/s.
    offered = 8 * 1000 / interval / 1e9
    print(
        f"{offered:6.0f}  {sink.packets_received[0]:9}  {len(log.dropped):7}"
        f"  {max(sink.waits[0]) * 1e6:8.0f} µs ",
        " ".join(map(str, log.dropped)) or "none",
    )


def main() -> None:
    print("Gbit/s  delivered  dropped  worst delay  dropped packets")
    for interval in (8e-6, 4e-6, 2e-6, 1e-6):
        run(interval)


if __name__ == "__main__":
    main()
