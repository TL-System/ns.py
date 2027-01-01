"""How long is a step of a training run if one rank computes longer than the others?

    each step:   every rank computes  -->  ring AllReduce of 48,000 bytes  -->  next step

Four ranks on one switch train a model together. In each step a rank computes its gradients, and an
AllReduce then adds up those of all ranks. The next step begins when the AllReduce is complete. The
computation takes 100 us. In step 2, rank 2 needs 180 us.

A rank enters the AllReduce when its computation is over, which `enter` says for each rank. The
AllReduce needs all ranks, so the step is longer by almost the whole 80 us: three ranks wait for one.

The columns are the time at which the first and the last rank enter, the end of the AllReduce, and
the length of the step.

Output:

    step   first in   last in   AllReduce done   length (us)
       1      100.0     100.0            216.6         216.6
       2      316.6     396.6            512.8         296.2
       3      612.8     612.8            729.5         216.6

    uv run python examples/training_steps.py
"""

import networkx as nx
import simpy

from ns.collectives import ring_all_reduce
from ns.collectives.rendezvous import RendezvousCollective
from ns.topos.network import Network

COMPUTE = [[100, 100, 100, 100], [100, 100, 180, 100], [100, 100, 100, 100]]  # us, for each step


def train() -> list[tuple[float, RendezvousCollective]]:
    """Run all steps. Return for each its start in seconds and its AllReduce."""
    env = simpy.Environment()
    hosts = ["a", "b", "c", "d"]
    graph = nx.star_graph(["switch", *hosts])
    graph.add_node("switch", type="switch")
    graph.add_nodes_from(hosts, type="host")
    net = Network(env, graph, rate=8e9, delay=0.5e-6)

    steps = []
    flows = 0
    for compute in COMPUTE:
        start = env.now
        run = RendezvousCollective(
            net,
            ring_all_reduce(len(hosts), 48_000),
            hosts,
            enter=[env.timeout(us * 1e-6) for us in compute],
            first_flow=flows,
        )
        flows += run.plan.count  # Each message of each step needs a flow ID of its own.
        env.run(until=run.done)
        steps.append((start, run))
    return steps


def main() -> None:
    print("step   first in   last in   AllReduce done   length (us)")
    for number, (compute, (start, run)) in enumerate(zip(COMPUTE, train(), strict=True), 1):
        begin, end = start * 1e6, run.completion_time * 1e6
        first, last = begin + min(compute), begin + max(compute)
        print(f"{number:4} {first:10.1f} {last:9.1f} {end:16.1f} {end - begin:13.1f}")


if __name__ == "__main__":
    main()
