"""A demultiplexing element that splits packet streams by flow_id.

A demultiplexer has one input and several outputs, and picks an output for each
packet. This one needs no table: the flow ID is itself the output number, so
flow 0 goes to the first output, flow 1 to the second, and so on. Use
`FIBDemux`, as the packet switches do, when a forwarding table should decide.

Picking an output takes no simulated time.
"""

from collections.abc import Sequence
from typing import Any

from ns.packet.packet import Packet


class FlowDemux:
    """Send each packet to the output whose index is its flow ID.

    The constructor takes a list of downstream elements for the
    corresponding output ports as its input. Nonnegative integer flow IDs index
    this list; unknown IDs or disconnected outputs use ``default`` when supplied.
    ``packets_dropped`` counts packets with no connected output or default. An
    output that is ``None`` is not connected.

    Parameters
    ----------
    outs: list or None
        downstream elements, indexed by flow ID. Defaults to None, which is no
        outputs.
    default:
        default downstream element. Defaults to None.
    """

    def __init__(self, outs: Sequence[Any] | None = None, default: Any = None) -> None:
        self.outs = outs if outs is not None else []
        self.default = default

        # Every arrival counts as received, including the dropped ones.
        self.packets_received = 0
        self.packets_dropped = 0

    def put(self, packet: Packet) -> Any:
        """Forward a packet, returning what the chosen output's `put` returns.

        Returns None if no output is found, which counts as a drop.
        """

        self.packets_received += 1
        flow_id = packet.flow_id

        # A negative ID is an unknown route, not Python's index from the end.
        out = (
            self.outs[flow_id]
            if isinstance(flow_id, int) and 0 <= flow_id < len(self.outs)
            else None
        )

        # Fall back to the default, and drop if there is none.
        if out is None:
            out = self.default
        if out is None:
            self.packets_dropped += 1
            return None

        return out.put(packet)
