"""One host sends far too much. Does a switch with a fair scheduler protect the other one?

    flow 0: 2 Mbit/s  --+
                        +--> switch, output of 8 Mbit/s --> sink
    flow 1: 16 Mbit/s --+

Flow 0 asks for a quarter of the link, and flow 1 for twice the link. `SimplePacketSwitch` sends the
packets in the order of their arrival. `FairPacketSwitch` has a scheduler at each output, here DRR
with equal weights. Packets are 1000 bytes, so each takes 1 ms on the link.

The scheduler protects flow 0 from waiting: its packets go next, and no longer behind all those of
flow 1. It does not protect it from loss, because both flows share the 20 places of the output, and
flow 1 takes each place that becomes free. With room for all packets, flow 0 loses nothing and
still does not wait.

The columns are the packets of each flow that arrive, of 25 and 200 sent in 0.1 s, and their mean
time in the switch.

Output:

                              flow 0             flow 1
    SimplePacketSwitch, 20      4 of 25    8.5 ms  115 of 200  17.5 ms
    FairPacketSwitch, 20        4 of 25    1.0 ms  115 of 200  17.7 ms
    FairPacketSwitch, None     25 of 25    1.6 ms  200 of 200  71.1 ms

    uv run python examples/fair_packet_switch.py
"""

from statistics import mean

import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.sink import PacketSink
from ns.switch.fair import FairPacketSwitch
from ns.switch.switch import SimplePacketSwitch


def run(fair: bool, places: int | None) -> None:
    env = simpy.Environment()
    if fair:
        switch = FairPacketSwitch(env, 1, 8e6, places, weights=[1, 1], server="DRR")
    else:
        switch = SimplePacketSwitch(env, 1, 8e6, places)
    switch.demux.fib = {0: 0, 1: 0}  # Both flows leave through output 0.
    switch.ports[0].out = sink = PacketSink(env)

    sources = []
    for flow, gap in enumerate((4e-3, 0.5e-3)):
        source = DistPacketGenerator(
            env,
            f"host {flow}",
            lambda gap=gap: gap,
            lambda: 1000,
            initial_delay=flow * 0.1e-3,
            finish=0.1,
            flow_id=flow,
        )
        source.out = switch
        sources.append(source)
    env.run()

    print(f"{type(switch).__name__ + ', ' + str(places):24}", end="")
    for flow, source in enumerate(sources):
        arrived, sent = sink.packets_received[flow], source.packets_sent
        print(f"{arrived:5} of {sent:<3} {mean(sink.waits[flow]) * 1e3:5.1f} ms", end="")
    print()


def main() -> None:
    print(" " * 26 + "flow 0             flow 1")
    run(fair=False, places=20)
    run(fair=True, places=20)
    run(fair=True, places=None)


if __name__ == "__main__":
    main()
