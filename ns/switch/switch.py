"""Packet switches with bounded FIFO or scheduled egress queues."""

from typing import Any

import simpy

from ns.demux.fib_demux import FIBDemux
from ns.packet.packet import Packet
from ns.port.port import Port, PortStats
from ns.scheduler.base import Classifier, by_flow
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer
from ns.scheduler.pfc import PFC
from ns.switch.fair import (
    FairPacketSwitch as FairPacketSwitch, PortCredits, port_credits,
)


class SimplePacketSwitch:
    """Route by flow ID to one FIFO per output at port_rate bits/s.

    Each of the nports outputs holds up to buffer_size packets including
    service. None allows unlimited residency and zero admits nothing.
    Connect ports[i].out and read resident counts on egress_ports[i].

    With ECN, PFC or credits, a FIFOServer chooses when to start service.
    Give a credit list with None for host-facing outputs.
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
        self.egress_ports: list[PortStats] = []
        plain = ecn is None and pfc is None and credit is None
        for port, pool in enumerate(port_credits(credit, nports)):
            name = f"{element_id}_{port}"
            if plain:
                output = Port(
                    env, port_rate, qlimit=buffer_size, element_id=name, debug=debug,
                )
                buffer = output
            else:
                output = FIFOServer(
                    env, port_rate, flow_classes, zero_buffer=True, debug=debug,
                    ecn=ecn, pfc=pfc, credit=pool,
                )
                buffer = output.set_buffer(buffer_size, name)
            self.ports.append(output)
            self.egress_ports.append(buffer)
        self.demux = FIBDemux(outs=self.ports)

    def put(self, packet: Packet) -> Any:
        """Route through the current demux and return the admission result."""
        return self.demux.put(packet)
