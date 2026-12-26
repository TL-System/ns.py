"""Packet switches with bounded FIFO or scheduled egress queues."""

from typing import Any

import simpy

from ns.demux.fib_demux import FIBDemux
from ns.packet.packet import Packet
from ns.port.port import Port
from ns.switch.fair import FairPacketSwitch as FairPacketSwitch


class SimplePacketSwitch:
    """Implements a packet switch with a FIFO bounded buffer on each of the outgoing ports.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    nports: int
        the total number of ports on this switch.
    port_rate: float
        the bit rate of the port.
    buffer_size: int
        Resident packet capacity per port, including the packet in service.
        None is unlimited; zero admits nothing; an exact fit is accepted.
    element_id: str
        The (optional) element ID of this component.
    debug: bool
        If True, prints more verbose debug information.
    """

    def __init__(
        self,
        env: simpy.Environment,
        nports: int,
        port_rate: float,
        buffer_size: int,
        element_id: str = "",
        debug: bool = False,
    ) -> None:
        self.env = env
        self.ports = []
        for port in range(nports):
            self.ports.append(
                Port(
                    env,
                    rate=port_rate,
                    qlimit=buffer_size,
                    limit_bytes=False,
                    element_id=f"{element_id}_{port}",
                    debug=debug,
                )
            )
        self.demux = FIBDemux(fib=None, outs=self.ports, default=None)

    def put(self, packet: Packet) -> Any:
        """Return the selected output's admission result or None on a drop."""
        return self.demux.put(packet)
