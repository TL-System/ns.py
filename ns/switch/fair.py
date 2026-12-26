"""Packet switches with one bounded buffer and scheduler per egress."""

from typing import Any

import simpy

from ns.demux.fib_demux import FIBDemux
from ns.packet.packet import Packet
from ns.port.port import Port
from ns.scheduler.base import Classifier, Scheduler, by_flow
from ns.scheduler.drr import DRRServer
from ns.scheduler.sp import SPServer
from ns.scheduler.virtual_clock import VirtualClockServer
from ns.scheduler.wfq import WFQServer
from ns.scheduler.wrr import WRRServer


SERVERS = {
    "SP": SPServer,
    "DRR": DRRServer,
    "WRR": WRRServer,
    "WFQ": WFQServer,
    "VirtualClock": VirtualClockServer,
}


class FairPacketSwitch:
    """Route by flow ID, then schedule by the class returned by flow_classes.

    Each rate-zero Port owns up to buffer_size resident packets, including
    the packet being serialized by the scheduler at port_rate bits/s. None
    allows unlimited residency and zero admits nothing. Connect outputs
    through ports[i].out and inspect buffer occupancy on egress_ports[i].

    Pass a list or dictionary of class weights for DRR, WRR or WFQ.
    SP takes priorities and VirtualClock takes reserved seconds per bit.
    """

    def __init__(
        self,
        env: simpy.Environment,
        nports: int,
        port_rate: float,
        buffer_size: int | None,
        weights: list | dict,
        server: str,
        flow_classes: Classifier = by_flow,
        element_id: str = "",
        debug: bool = False,
    ) -> None:
        if server not in SERVERS:
            raise ValueError(f"Scheduler type must be one of {', '.join(SERVERS)}.")
        server_type = SERVERS[server]
        self.env = env
        self.ports: list[Scheduler] = []
        self.egress_ports: list[Port] = []
        for port in range(nports):
            buffer = Port(
                env, rate=0, qlimit=buffer_size, zero_downstream_buffer=True,
                element_id=f"{element_id}_{port}", debug=debug,
            )
            scheduler = server_type(
                env, port_rate, weights, flow_classes, zero_buffer=True, debug=debug,
            )
            buffer.out = scheduler
            self.egress_ports.append(buffer)
            self.ports.append(scheduler)
        self.demux = FIBDemux(outs=self.egress_ports)

    def put(self, packet: Packet) -> Any:
        """Return the selected output's admission result or None on a drop."""
        return self.demux.put(packet)
