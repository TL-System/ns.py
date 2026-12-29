"""A demultiplexer that routes packets with a forwarding table.

A demultiplexer has one input and several outputs, and picks an output for each
packet. Here the choice comes from a forwarding information base (FIB), a table
that says which output port each flow takes. A flow is a stream of packets with
the same `flow_id`.

The packet switches of ns.py route with this class. A switch keeps a `FIBDemux`
in its `demux` attribute, whose outputs are the switch's output buffers, and
`demux.fib` is the switch's forwarding table.

Picking an output takes no simulated time.
"""

from collections.abc import Callable, Hashable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ns.packet.packet import Packet


@dataclass
class SprayPorts:
    """One flow's outputs at this switch, indexed by the packet's path."""

    # Store just the paths that pass through this switch.
    ports: dict[int, int] = field(default_factory=dict)

    # Only the first switch has a sequence of choices. Later switches read
    # the choice from the packet, even where several paths meet and split again.
    choices: Iterator[int] | None = None
    # In ecmp mode the sequence gives entropy values. Keep both the value
    # and the path it chose, even when several values take the same path.
    path_of: Callable[[int], int] | None = None

    def for_packet(self, packet: Packet) -> int:
        """Choose before admission, so even a dropped packet uses its turn."""
        if self.choices is not None:
            choice = next(self.choices)
            if self.path_of is not None:
                packet.spray_value = choice
                choice = self.path_of(choice)
            packet.spray_index = choice

        # A missing path goes to the default output like any invalid port.
        if packet.spray_index is None:
            return -1
        return self.ports.get(packet.spray_index, -1)


class FIBDemux:
    """Send each packet to the output that the forwarding table gives its flow.

    The constructor takes a list of downstream elements for the
    corresponding output ports as its input. Terminal deliveries in ``ends``
    (flows that stop here, such as at their receiver) take precedence over
    routes. Unknown routes, invalid port indexes, and disconnected outputs
    (``None``) use ``default``; otherwise they count as a drop.

    Replies travel against the data, so they need a second table. For host-based
    TCP and RoCE, set ``feedback[flow_id]`` to the return port. ACKs, NACKs
    (negative acknowledgments) and congestion notifications share the data flow
    ID. A reply without an entry in ``feedback`` follows ``fib``.

    Parameters
    ----------
    fib: dict or None
        forwarding information base. Each flow ID maps to an output port,
        an index into outs starting at 0. For a flow set up by `Network.spray`
        it maps to `SprayPorts` instead. Defaults to None, an empty table.
    outs: list or None
        list of downstream elements corresponding to the output ports. Defaults
        to None, which is no outputs.
    ends: dict or None
        terminal downstream elements keyed by flow ID. Defaults to None, which
        is an empty dict.
    default:
        default downstream element. Defaults to None.
    """

    def __init__(
        self,
        fib: Mapping[Any, int | SprayPorts] | None = None,
        outs: Sequence[Any] | None = None,
        ends: Mapping[Any, Any] | None = None,
        default: Any = None,
    ) -> None:
        # The output ports, and where to send what cannot be routed.
        self.outs = outs if outs is not None else []
        self.default = default

        # Every arrival counts as received, including the dropped ones.
        self.packets_received = 0
        self.packets_dropped = 0

        # The tables are kept, not copied, so later changes to them take effect.
        # `fib` gives the port for data, `feedback` the port for replies, and
        # `ends` the element for a flow that stops here.
        self.fib = fib if fib is not None else {}
        self.feedback: dict[Hashable, int | SprayPorts] = {}
        self.ends = ends if ends is not None else {}

    def put(self, packet: Packet) -> Any:
        """Forward a packet, returning what the chosen output's `put` returns.

        Returns None if no output is found, which counts as a drop.
        """

        self.packets_received += 1
        flow_id = packet.flow_id

        # A flow that stops here needs no route.
        if flow_id in self.ends:
            out = self.ends[flow_id]
        else:
            port = self.fib.get(flow_id)

            # A reply (it carries an acknowledgment number, or is a RoCE control
            # packet) takes the return port of its flow, if one is set.
            if self.feedback and (packet.ack is not None or packet.is_roce_control):
                port = self.feedback.get(flow_id, port)

            # Ordinary flows already have a port number. For a sprayed flow
            # the path chooses the port and the flow ID stays the same.
            if not isinstance(port, int):
                port = port.for_packet(packet) if isinstance(port, SprayPorts) else -1

            # Turn the port number into an element. The range check stops a
            # negative number from counting from the end of the list.
            out = self.outs[port] if 0 <= port < len(self.outs) else None

        # Fall back to the default, and drop if there is none.
        if out is None:
            out = self.default
        if out is None:
            self.packets_dropped += 1
            return None

        # Only routing failures use the default. An exception raised by a
        # downstream element must propagate, without sending the packet twice.
        return out.put(packet)
