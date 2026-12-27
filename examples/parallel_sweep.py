"""
Runs many independent simulations at the same time, one per processor core.

A single simulation uses one core, because its events depend on each other. A sweep over
loads or random seeds is different: each run is independent, so it can have its own
process. This example repeats the M/M/1 queue of mm1.py for several loads and seeds, and
compares the average delay with the theoretical value 1 / (μ - λ).

    one process per run:  (load, seed) --> source --> port --> sink --> mean delay

The load is the fraction of time that the link is busy, λ / μ. The delay grows
steeply as it approaches 1: the table shows about 1.0, 1.3, 2.0 and 4.1 s for
loads of 0.2 to 0.8, close to the theory. Each row averages eight runs.

    uv run python examples/parallel_sweep.py

Each process builds its own environment and random generator from the arguments of
`simulate`. The results are therefore the same in any order and with any number of cores.
"""

import random
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from itertools import product
from statistics import mean

import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.sink import PacketSink
from ns.port.port import Port

# The sweep: every load is run with every seed.
LOADS = [0.2, 0.4, 0.6, 0.8]
SEEDS = range(8)
SERVICE_RATE = 1.25  # packets per second: 1000 bits/s and 100 bytes on average


def simulate(load: float, seed: int) -> float:
    """Return the average delay in seconds of one run."""

    # A private generator, so that the run depends on nothing but the arguments.
    rng = random.Random(seed)
    env = simpy.Environment()

    # Poisson arrivals at rate load * μ, and exponential sizes of 100 bytes on
    # average.
    source = DistPacketGenerator(
        env,
        "source",
        partial(rng.expovariate, load * SERVICE_RATE),
        partial(rng.expovariate, 0.01),
    )

    # One FIFO port of 1000 bit/s with no limit, then the sink.
    port = Port(env, rate=1000)
    sink = PacketSink(env)
    source.out = port
    port.out = sink

    # 20000 seconds of simulation time. The source has flow ID 0.
    env.run(until=20000)
    return mean(sink.waits[0])


def main() -> None:
    runs = list(product(LOADS, SEEDS))

    # `zip(*runs)` turns the pairs into one list of loads and one of seeds.
    with ProcessPoolExecutor() as pool:
        delays = dict(zip(runs, pool.map(simulate, *zip(*runs)), strict=True))

    # One row per load. The theory is that of the M/M/1 queue, 1 / (μ - λ).
    print("load  simulated  theory")
    for load in LOADS:
        average = mean(delays[load, seed] for seed in SEEDS)
        theory = 1 / (SERVICE_RATE - load * SERVICE_RATE)
        print(f"{load:4.1f}  {average:7.3f} s  {theory:4.3f} s")


# Python starts each new process by importing this file, so guard the main program.
if __name__ == "__main__":
    main()
