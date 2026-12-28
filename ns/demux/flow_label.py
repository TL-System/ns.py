"""Routing by flow label: each switch hashes the label of a packet to choose among equal links.

An IPv6 header has a 20-bit "flow label". A switch that includes it in its ECMP hash (equal-cost
multipath) sends packets with the same label down the same path, and a sender can move its flow by
changing the label. PLB does this (see `ns.flow.plb`).

`Network.route_by_label` installs the tables. The sending host then has the flow's `FlowLabels`, and
each switch on the way one `LabelPorts` for data and one for replies. A reply carries the label of the
data packet that it answers (Falcon 1.2.0 §9.1.6), so a move changes the way back too.
"""

from dataclasses import dataclass, field

from ns.demux.fib_demux import SprayPorts
from ns.packet.packet import Packet
from ns.utils.splitmix import mix

# The flow label of an IPv6 header has 20 bits (Falcon 1.2.0, Table 25).
LABEL_COUNT = 1 << 20


@dataclass(frozen=True)
class FlowLabels:
    """The labels of one flow: the first one, and a new one for each move."""

    # The seed of the simulation, and the number that stands for the flow in every hash.
    seed: int
    key: int

    def after(self, moves: int) -> int:
        """Draw the label that the flow has after so many moves, from 0 at its start.

        Falcon asks only for a random label. A hash of the number of moves gives the same labels in
        every run. Two labels can be equal or lead down the same path, as with any random draw.
        """
        return mix(self.seed ^ int.from_bytes(b"PLB_LABL"), self.key, moves) % LABEL_COUNT


@dataclass
class LabelPorts(SprayPorts):
    """One flow's outputs at one switch, in one direction. The label chooses among them."""

    # The seed and the flow's number for this direction, as the switches hash them.
    seed: int = 0
    key: int = 0

    # The number of this switch in the network, and how many switches come before it.
    switch: int = 0
    hop: int = 0

    # The outputs that lie on a shortest path, in the order of the nodes behind them.
    outputs: list[int] = field(default_factory=list)

    def for_packet(self, packet: Packet) -> int:
        """Hash the label with the flow, the switch and the hop."""

        # Going down there is just one way, and nothing to hash.
        if len(self.outputs) == 1:
            return self.outputs[0]

        label = packet.flow_label
        if label is None:
            raise ValueError(
                f"Flow {packet.flow_id!r} is routed by label, but its packet has none. "
                "Only SwiftRoCE and FalconRoCE set flow labels."
            )
        draw = mix(self.seed ^ int.from_bytes(b"SPRAY_HP"), self.key, label, self.switch, self.hop)
        return self.outputs[draw % len(self.outputs)]
