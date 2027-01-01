"""ECN marks packets that find a long queue, long before the queue is full.

    a burst of eight 1000-byte packets --> queue (8 Gbit/s) --> sink

With Explicit Congestion Notification (ECN) a queue sets the "congestion
experienced" (CE) mark on a packet instead of dropping it, and the sender slows
down when it hears of the marks. The depth d is the bytes waiting, including the
arriving packet. A step marks every packet with d of at least K. A ramp marks
none below kmin, then with probability pmax * (d - kmin) / (kmax - kmin), and
every packet from kmax on.

All packets arrive at once, so packet n finds d = n * 1000 bytes. The step is at
K = 5000: packets 5 to 8 are marked. With mark_at="departure" the step looks at
what a packet leaves behind when it is sent, (8 - n) * 1000 bytes. Then packets 1
to 3 are marked, and the sender hears of the queue sooner.

The ramp has kmin = 2000, kmax = 6000 and pmax = 0.5, so the probability is
0.5 * (d - 2000) / 4000, for example 0.25 at d = 4000, and 1 from d = 6000.

The output shows for each depth on arrival whether the step, the step at departure
and one run of the ramp (seed 0) marked the packet (x), the share of 2000 seeds that
marked it, and the probability from the formula.

Output:

    depth  step  departure  ramp  share of seeds  formula
     1000     .          x     .           0.000    0.000
     2000     .          x     .           0.000    0.000
     3000     .          x     x           0.127    0.125
     4000     .          .     .           0.245    0.250
     5000     x          .     .           0.396    0.375
     6000     x          .     x           1.000    1.000
     7000     x          .     x           1.000    1.000
     8000     x          .     x           1.000    1.000

    uv run python examples/ecn.py
"""

import simpy

from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer


def marks(ramp: ECNRamp) -> list[bool]:
    """Send the burst through a queue with this ramp and return the CE marks."""
    env = simpy.Environment()
    queue = FIFOServer(env, 8e9, ecn=ramp)
    queue.out = PacketSink(env)

    packets = [Packet(0, 1000, number) for number in range(8)]
    for packet in packets:
        queue.put(packet)  # the queue marks on arrival
    env.run()
    return [packet.ce for packet in packets]


def main() -> None:
    # Thresholds and capacity are in bytes of waiting packets.
    step = marks(ECNRamp(kmin=5000, kmax=5000, pmax=1, capacity=8000))
    one_run = marks(ECNRamp(kmin=2000, kmax=6000, pmax=0.5, capacity=8000))

    leaving = marks(ECNRamp(5000, 5000, 1, 8000, mark_at="departure"))

    # One run is luck. Many seeds show the probability at each depth.
    seeds = 2000
    runs = [marks(ECNRamp(2000, 6000, 0.5, 8000, seed=seed)) for seed in range(seeds)]

    print("depth  step  departure  ramp  share of seeds  formula")
    for index in range(8):
        depth = 1000 * (index + 1)
        share = sum(run[index] for run in runs) / seeds

        # The same rule as in the docstring.
        if depth >= 6000:
            chance = 1.0
        else:
            chance = max(0.0, 0.5 * (depth - 2000) / 4000)

        print(
            f"{depth:5}     {'x' if step[index] else '.'}          {'x' if leaving[index] else '.'}"
            f"     {'x' if one_run[index] else '.'}"
            f"           {share:.3f}    {chance:.3f}"
        )


if __name__ == "__main__":
    main()
