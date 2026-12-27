"""Packet switches with one bounded buffer and scheduler per egress."""

from typing import Any

import simpy

from ns.demux.fib_demux import FIBDemux
from ns.packet.packet import Packet
from ns.port.port import PortStats
from ns.scheduler.base import Classifier, Scheduler, by_flow
from ns.scheduler.credit import Credit
from ns.scheduler.drr import DRRServer
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.pfc import PFC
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

type PortCredits = Credit | list[Credit | None] | None


def port_credits(credit: PortCredits, nports: int) -> list[Credit | None]:
    """An output facing a host returns input credits but spends none."""
    if credit is None or isinstance(credit, Credit):
        return [credit] * nports
    if len(credit) != nports:
        raise ValueError("Give one credit setting per switch port.")
    return credit


class FairPacketSwitch:
    """Route by flow ID, then schedule by the class returned by flow_classes.

    Each scheduler holds up to buffer_size resident packets, including
    the packet being serialized by the scheduler at port_rate bits/s. None
    allows unlimited residency and zero admits nothing. Connect outputs
    through ports[i].out and inspect buffer occupancy on egress_ports[i].

    Pass a list or dictionary of class weights for DRR, WRR or WFQ.
    SP takes priorities and VirtualClock takes reserved seconds per bit.
    Set credit per port with a list, using None for host-facing outputs.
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
        *,
        ecn: ECNRamp | None = None,
        pfc: PFC | None = None,
        credit: PortCredits = None,
        telemetry: bool = False,
    ) -> None:
        if server not in SERVERS:
            raise ValueError(f"Scheduler type must be one of {', '.join(SERVERS)}.")
        server_type = SERVERS[server]
        self.env = env
        self.ports: list[Scheduler] = []
        self.egress_ports: list[PortStats] = []
        for port, pool in enumerate(port_credits(credit, nports)):
            scheduler = server_type(
                env,
                port_rate,
                weights,
                flow_classes,
                zero_buffer=True,
                debug=debug,
                ecn=ecn,
                pfc=pfc,
                credit=pool,
                telemetry=telemetry,
            )
            self.ports.append(scheduler)
            name = f"{element_id}_{port}"
            self.egress_ports.append(scheduler.set_buffer(buffer_size, name))
        self.demux = FIBDemux(outs=self.egress_ports)

    def put(self, packet: Packet) -> Any:
        """Route through the current demux and return the admission result."""
        return self.demux.put(packet)
