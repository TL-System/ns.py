"""How does one stream of packets become several? Copy, draw or sort them.

                 +--> out 1                       +--> out 1
    packets --> split              packets --> choose
                 +--> out 2                       +--> out 2

A splitter copies: every output gets every packet. A demultiplexer chooses: each packet
goes to one output. 1000 packets of flows 0, 1, 2 and 3 in turn go through each of them.

`Splitter` has two outputs, and `NWaySplitter` as many as you ask for. `RandomDemux` draws
an output for each packet, here with the weights 1 and 3, so the second one gets about
750. `FlowDemux` takes the flow ID as the number of the output. Here it has outputs for
flows 0 and 1 and a default for all others, which gets half of the packets.

Output:

    Splitter      1000  1000
    NWaySplitter  1000  1000  1000
    RandomDemux    227   773
    FlowDemux      250   250   500

    uv run python examples/split_and_choose.py
"""

import random
from typing import Any

import simpy

from ns.demux.flow_demux import FlowDemux
from ns.demux.random_demux import RandomDemux
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.utils.splitter import NWaySplitter, Splitter


def count(name: str, element: Any, sinks: list[PacketSink]) -> None:
    """Send 1000 packets through the element, and print what each output got."""
    for number in range(1000):
        element.put(Packet(0, 1000, number, flow_id=number % 4))
    print(f"{name:12}", *(f"{sum(sink.packets_received.values()):5}" for sink in sinks))


def main() -> None:
    random.seed(1)  # RandomDemux draws from Python's own generator
    env = simpy.Environment()

    def sinks(number: int) -> list[PacketSink]:
        return [PacketSink(env) for _ in range(number)]

    two = Splitter()
    two.out1, two.out2 = outs = sinks(2)
    count("Splitter", two, outs)

    many = NWaySplitter(3)
    many.outs = outs = sinks(3)
    count("NWaySplitter", many, outs)

    draw = RandomDemux(env, [1, 3])
    draw.outs = outs = sinks(2)
    count("RandomDemux", draw, outs)

    outs = sinks(3)
    count("FlowDemux", FlowDemux(outs[:2], default=outs[2]), outs)


if __name__ == "__main__":
    main()
