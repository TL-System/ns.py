"""Packet switches with bounded FIFO or scheduled egress queues."""

from typing import Any

import simpy

from ns.demux.fib_demux import FIBDemux
from ns.packet.packet import Packet
from ns.port.port import Port
from ns.scheduler.base import Classifier, by_flow
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer
from ns.scheduler.pfc import PFC
from ns.switch.fair import (
    EgressBuffer, FairPacketSwitch as FairPacketSwitch, PortCredits, port_credits,
)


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
    ecn, pfc, credit:
        With any of these options, connect outputs on ports[i] and read
        resident counts on egress_ports[i] as for FairPacketSwitch.
        A credit list uses None for links to hosts.
    """

    def __init__(
        self,
        env: simpy.Environment,
        nports: int,
        port_rate: float,
        buffer_size: int | None,
        element_id: str = "",
        debug: bool = False,
        *,
        ecn: ECNRamp | None = None,
        pfc: PFC | None = None,
        credit: PortCredits = None,
        flow_classes: Classifier = by_flow,
    ) -> None:
        self.env = env
        self.ports: list[Port | FIFOServer] = []
        self.egress_ports: list[Port] = []
        plain = ecn is None and pfc is None and credit is None
        for port, pool in enumerate(port_credits(credit, nports)):
            name = f"{element_id}_{port}"
            if plain:
                buffer = Port(
                    env, port_rate, qlimit=buffer_size, element_id=name, debug=debug,
                )
                self.ports.append(buffer)
            else:
                scheduler = FIFOServer(
                    env, port_rate, flow_classes, zero_buffer=True, debug=debug,
                    ecn=ecn, pfc=pfc, credit=pool,
                )
                buffer = EgressBuffer(scheduler, buffer_size, name)
                self.ports.append(scheduler)
            self.egress_ports.append(buffer)
        self.demux = FIBDemux(outs=self.ports if plain else self.egress_ports)

    def put(self, packet: Packet) -> Any:
        """Return the selected output's admission result or None on a drop."""
        return self.demux.put(packet)
