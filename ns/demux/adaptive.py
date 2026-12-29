"""Adaptive routing: a switch sends each packet to a lightly loaded one of its equal links.

This is DRILL (Ghorbani et al., "DRILL: Micro Load Balancing for Low-latency Data Center Networks",
SIGCOMM 2017). For each packet the switch draws two of its outputs at random, and takes the one with
the fewest bytes among these two and the output that it chose last (section 3.2.2, with d = 2 samples
and m = 1 remembered output, as in the evaluation of the paper). It uses nothing but its own queues.

`Network.route_adaptive` installs one `AdaptivePorts` for each direction of a flow at a switch.
All flows, including their replies, share the switch's `Drill`.

The paper leaves some points open. As in Days, a load is in bytes, with the whole packet in service
until its last bit has left. In a tie the first sample wins, then the second.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

import simpy

from ns.demux.fib_demux import SprayPorts
from ns.packet.packet import Packet
from ns.port.port import PortStats
from ns.utils.schedule import to_ns
from ns.utils.splitmix import mix


def samples(seed: int, switch: int, decision: int, count: int) -> tuple[int, int]:
    """Draw two different positions among `count` outputs, for one decision of one switch.

    The paper asks for a random choice. A hash of the number of the decision gives the same choices
    in every run with this seed.
    """
    first = mix(seed ^ int.from_bytes(b"DRILL_S1"), switch, decision) % count

    # The second comes from the positions that remain, so it moves up by one from the first on.
    second = mix(seed ^ int.from_bytes(b"DRILL_S2"), switch, decision) % (count - 1)
    return first, second + (second >= first)


def choose(load: Callable[[int], float], first: int, second: int, memory: int | None) -> int:
    """Return the output with the smallest load. A later one wins only with strictly fewer bytes."""
    best = first
    for port in (second, memory):
        if port is not None and load(port) < load(best):
            best = port
    return best


class Drill:
    """The choices of one switch, which all its flows share.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    seed: int
        fixes the samples.
    switch: int
        the number of this switch in the network.
    buffers: sequence of PortStats
        the buffer of each output, as in `egress_ports` of the switch.
    outputs: list
        the outputs among which there is a choice.
    """

    def __init__(
        self,
        env: simpy.Environment,
        seed: int,
        switch: int,
        buffers: Sequence[PortStats],
        outputs: list[int],
    ) -> None:
        self.env = env
        self.seed = seed
        self.switch = switch
        self.buffers = buffers
        self.outputs = outputs

        # The output of the last decision, and how many there were.
        self.memory: int | None = None
        self.decisions = 0

    def load(self, port: int) -> float:
        """The bytes at an output: those that wait, and the whole packet that it is sending.

        A packet whose last bit leaves in this nanosecond still counts, whichever event ran first.
        """
        buffer = self.buffers[port]

        # Reading `byte_size` first removes the packets that have left.
        _ = buffer.byte_size
        return buffer.bytes_for_arrival(to_ns(self.env.now))

    def select(self) -> int:
        """Choose the output of one packet, and remember it.

        The switch chooses before the queue admits, so a dropped packet counts too.
        """
        i, j = samples(self.seed, self.switch, self.decisions, len(self.outputs))
        self.memory = choose(self.load, self.outputs[i], self.outputs[j], self.memory)
        self.decisions += 1
        return self.memory


@dataclass
class AdaptivePorts(SprayPorts):
    """One flow's outputs at one switch: with more than one, the switch chooses for every packet."""

    # The outputs that lie on a shortest path, in the order of the nodes behind them.
    outputs: list[int] = field(default_factory=list)

    # The switch's choices. None if there is only one output, which draws nothing.
    drill: Drill | None = None

    def for_packet(self, packet: Packet) -> int:
        """Choose before admission."""
        return self.outputs[0] if self.drill is None else self.drill.select()
