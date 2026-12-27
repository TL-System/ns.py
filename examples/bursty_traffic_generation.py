"""Bursty traffic from a Markovian arrival process (MAP), plotted as a trace.

    pg --> ps

A MAP has a hidden state, the phase, which jumps at random and sets how fast
packets are generated. The three phases used here are about:

- 95 packets/s, for some 50 ms at a time;
- 29000 packets/s, for some 6 ms at a time: a burst of about 160 packets;
- 0.7 packets/s, for some 0.8 s at a time: a quiet spell.

Packet sizes are uniform from 100 to 1500 bytes. The source runs for 18 s. The
plot shows one dot per packet, at its time of creation and at its size, so that
bursts appear as dense columns and quiet spells as gaps. Nothing is printed, and
the random numbers are not seeded, so every run draws a different trace.

    uv run python examples/bursty_traffic_generation.py
"""

from functools import partial
from random import randint, seed

import matplotlib.pyplot as plt
import numpy as np
import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.sink import PacketSink
from ns.utils.generators.MAP_MSP_generator import BMAP_generator

MIN_PKT_SIZE = 100
MAX_PKT_SIZE = 1500


def packet_size(myseed=None):
    """A uniform size in bytes. Without a seed, each call draws a new one."""
    seed(myseed)
    return randint(MIN_PKT_SIZE, MAX_PKT_SIZE)


def interarrival(y):
    """Return the next gap in seconds from the generator `y`."""
    try:
        return next(y)
    except StopIteration:
        return


if __name__ == "__main__":
    env = simpy.Environment()
    ps = PacketSink(env)

    # Both in seconds. The source stops before the run does.
    simulation_time = 20
    pg_duration = 18

    # Two ways to draw the gaps between packets. The first is an on/off source
    # with Pareto durations. It is kept here as a string, so it does not run.

    # (1) to generate inter-arrival times ~ pareto-onoff model
    """
    y = pareto_onoff_generator(on_min=0.5 / 3,
                                on_alpha=1.5,
                                off_min=0.5 / 3,
                                off_alpha=1.5,
                                on_rate=2e5,
                                pktsize=(MIN_PKT_SIZE + MAX_PKT_SIZE) / 2)
    """

    # (2) to generate inter-arrival times ~ MAP or BMAP model
    # Rates per second. D1 holds the arrivals: its diagonal gives the packet rate
    # of each phase. D0 holds the jumps between phases that bring no packet, and
    # each row of D0 and D1 together sums to zero.
    D0 = np.array(
        [
            [-114.46031, 11.3081, 8.42701],
            [158.689, -29152.1587, 20.5697],
            [1.08335, 0.188837, -1.94212],
        ]
    )
    D1 = np.array([[94.7252, 0.0, 0.0], [0.0, 2.89729e4, 0.0], [0.0, 0.0, 0.669933]])
    y = BMAP_generator([D0, D1])

    # The source takes its gaps and sizes from functions with no parameters.
    iat_dist = partial(interarrival, y)

    # pkt_size_dist = partial(packet_size, myseed=10)
    pkt_size_dist = partial(packet_size)

    pg = DistPacketGenerator(
        env,
        "flow_1",
        iat_dist,
        pkt_size_dist,
        flow_id="flow_1",
        initial_delay=0.0,
        finish=pg_duration,
    )

    # No links and no queues: the sink sees the traffic as it was generated.
    pg.out = ps

    env.run(until=simulation_time)

    # The creation times in seconds and the sizes in bytes of all packets.
    gen_time_stamps = ps.packet_times["flow_1"]
    gen_pkt_sizes = ps.packet_sizes["flow_1"]
    plt.figure(figsize=(10, 3))
    plt.plot(gen_time_stamps, gen_pkt_sizes, "o", ms=3)
    plt.title("sample path of synthetic trace")
    plt.xlabel("time (sec)")
    plt.ylabel("pkt size (byte")
    plt.show()
