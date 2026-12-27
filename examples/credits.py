"""Link credits: a sender never has more on the way than the receiver has room for.

    sender (8 Gbit/s) ---- wire, 1 µs ----> receiver queue --> sink
              ^                                  |
              +-------- credits, 1 µs -----------+

The sender starts with a pool of credits, here one per 1000 bytes. It spends one
to send a packet and waits when it has none. The receiver returns a credit when
the packet starts to leave its queue, which frees the room. So no packet can find
the queue full, and nothing needs to be dropped. The price: on a long link a
small pool leaves the sender idle, waiting for credits to come back.

First the receiver is slow (2 Gbit/s) and holds 4 waiting packets. Without
credits it loses packets, with 4 credits it does not.

Then the receiver is as fast as the sender. A credit is back one round trip after
it was spent: 1 µs to send the packet, 1 µs on the wire, 64 ns to send the
64-byte return and 1 µs back, 3.064 µs in all. So a pool of N packets gives at
most N * 8000 bits / 3.064 µs, up to the 8 Gbit/s of the link: 2.6 Gbit/s for 1,
5.2 for 2, and the full link for 4.

The output shows losses and the longest queue, then the speed over 100 packets.
It counts from time zero, so it includes the 3 µs that the first packet needs to
get through: with 4 credits, 100 packets take 102 µs, which is 7.84 Gbit/s.

Output:

    slow receiver, no credits: delivered  9, dropped 11, longest queue 4
    slow receiver,  4 credits: delivered 20, dropped  0, longest queue 4

    pool  delivered  Gbit/s
       1        100    2.61
       2        100    5.19
       4        100    7.84

    uv run python examples/credits.py
"""

import simpy

from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.port.wire import Wire
from ns.scheduler.credit import Credit
from ns.scheduler.fifo import FIFOServer


class QueueLog:
    """Pass packets to the queue and remember its longest length."""

    def __init__(self, queue: FIFOServer) -> None:
        self.queue = queue
        self.longest = 0

    def put(self, packet: Packet) -> simpy.Event | None:
        admitted = self.queue.put(packet)
        self.longest = max(self.longest, self.queue.total_packets())
        return admitted


def run(
    credit: Credit | None, rate: float, room: int | None, count: int
) -> tuple[PacketSink, FIFOServer, QueueLog]:
    """Send `count` packets of 1000 bytes to a receiver of `rate` bits/s."""
    env = simpy.Environment()

    # The receiver: `room` is the most packets that may wait there.
    receiver = FIFOServer(env, rate, waiting_limit=room)
    receiver.out = sink = PacketSink(env)

    # The sender holds the pool of its own link. The wire delays by 1 µs.
    sender = FIFOServer(env, 8e9, credit=credit)
    sender.out = wire = Wire(env, delay_dist=1e-6)
    wire.out = log = QueueLog(receiver)

    for number in range(count):
        sender.put(Packet(0, 1000, number))
    env.run()
    return sink, receiver, log


def main() -> None:
    # A pool of 4 units of 1000 bytes matches the room for 4 packets.
    pool = Credit(initial_credits=4, unit_bytes=1000, reverse_delay=1e-6)
    for name, credit in (("no", None), (" 4", pool)):
        sink, receiver, log = run(credit, 2e9, 4, 20)
        print(
            f"slow receiver, {name} credits: delivered {sink.packets_received[0]:2},"
            f" dropped {receiver.packets_dropped:2}, longest queue {log.longest}"
        )

    print("\npool  delivered  Gbit/s")
    for units in (1, 2, 4):
        pool = Credit(initial_credits=units, unit_bytes=1000, reverse_delay=1e-6)
        sink, _, _ = run(pool, 8e9, None, 100)

        # Bytes to bits, over the time from start to the last delivery.
        speed = 8 * sink.bytes_received[0] / sink.last_arrival[0]
        print(f"{units:4}  {sink.packets_received[0]:9}  {speed / 1e9:6.2f}")


if __name__ == "__main__":
    main()
