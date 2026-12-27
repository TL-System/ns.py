"""Priority flow control (PFC) pauses a fast sender instead of dropping packets.

    20 packets --> fast link (8 Gbit/s) --> log --> slow queue (2 Gbit/s) --> sink
                        ^                               |
                        +-------- PAUSE / RESUME -------+

A packet that arrives at a full queue is lost. With PFC the queue counts the bytes
that wait in it. At XOFF (2000 bytes, "transmit off") it tells the sender to pause,
and at XON (1000 bytes, "transmit on") to go on. The room between XOFF and the
capacity (5000 bytes) takes what is already on its way. Each priority (a kind of
traffic) is counted and paused separately, so the others can still pass. Here all
packets have the same one.

A 1000-byte packet takes 1 µs on the fast link and 4 µs on the slow one. So
without PFC the packets arrive every 1 µs and leave every 4 µs, and the queue of
5 packets overflows. With PFC nothing is lost, and all 20 need 20 * 4 = 80 µs on
the slow link after the first one reaches it at 1 µs, so the run ends at 81 µs.

The output shows when packets reached the slow queue (noted by the log, a gap is a
pause), how many were delivered and dropped, and when the last one left.

Output:

    Without PFC
      arrivals (µs): 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20
      delivered 10, dropped 10, done at 41 µs
    With PFC
      arrivals (µs): 1 2 3 4 10 11 18 19 26 27 34 35 42 43 50 51 58 59 66 67
      delivered 20, dropped 0, done at 81 µs

    uv run python examples/pfc.py
"""

import simpy

from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.scheduler.fifo import FIFOServer
from ns.scheduler.pfc import PFC


class ArrivalLog:
    """Note when each packet passes, and hand it on unchanged."""

    def __init__(self, env: simpy.Environment, out: FIFOServer) -> None:
        self.env = env
        self.out = out
        self.times: list[float] = []

    def put(self, packet: Packet) -> simpy.Event | None:
        self.times.append(self.env.now)
        return self.out.put(packet)


def run(pfc: PFC | None) -> None:
    env = simpy.Environment()

    # Both runs have the same slow queue with room for 5 waiting packets.
    slow = FIFOServer(env, 2e9, waiting_limit=5, pfc=pfc)
    slow.out = sink = PacketSink(env)

    # The fast link sends into the slow queue, and PFC pauses it when needed.
    fast = FIFOServer(env, 8e9)
    fast.out = log = ArrivalLog(env, slow)

    for number in range(20):
        fast.put(Packet(0, 1000, number))  # 1000 bytes each
    env.run()

    # Times are in seconds: 1e6 turns them into microseconds.
    print("  arrivals (µs):", *(round(t * 1e6) for t in log.times))
    print(
        f"  delivered {sink.packets_received[0]}, dropped {slow.packets_dropped},"
        f" done at {round(sink.last_arrival[0] * 1e6)} µs"
    )


def main() -> None:
    print("Without PFC")
    run(None)

    # Thresholds in bytes of waiting packets.
    print("With PFC")
    run(PFC(xoff=2000, xon=1000, buffer_capacity=5000))


if __name__ == "__main__":
    main()
