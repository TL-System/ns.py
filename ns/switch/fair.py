"""Packet switches with one bounded buffer and scheduler per egress."""

from typing import Any

import simpy

from ns.demux.fib_demux import FIBDemux
from ns.packet.packet import Packet
from ns.port.port import Port
from ns.scheduler.base import Classifier, Scheduler, by_flow
from ns.scheduler.credit import Credit, refuse_loss
from ns.scheduler.drr import DRRServer
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.pfc import PFC
from ns.scheduler.sp import SPServer
from ns.scheduler.virtual_clock import VirtualClockServer
from ns.scheduler.wfq import WFQServer
from ns.scheduler.wrr import WRRServer
from ns.utils.schedule import to_ns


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


class EgressBuffer(Port):
    """A rate-zero buffer that retains only packets accepted for service."""

    def __init__(
        self, scheduler: Scheduler, limit: int | None, element_id: str,
    ) -> None:
        super().__init__(
            scheduler.env, 0, qlimit=limit, zero_downstream_buffer=True,
            element_id=element_id, debug=scheduler.debug,
        )
        self.out = scheduler

    def put(self, packet: Packet) -> simpy.Event | None:
        """A policy drop must not occupy a resident slot even for an instant."""
        self.packets_received += 1
        packet.perhop_time[self.element_id] = self.env.now
        count, _ = self._occupancy.for_arrival(to_ns(self.env.now))
        if self.qlimit is None or count < self.qlimit:
            accepted = self.out.put(packet)
            if accepted is not None:
                self._occupancy.admit(packet.size)
                assert self._retained is not None
                self._retained.put(packet)
                self.out.retain(packet, self.update, self._retained)
                return accepted
        refuse_loss(packet)
        self.packets_dropped += 1
        return None


class FairPacketSwitch:
    """Route by flow ID, then schedule by the class returned by flow_classes.

    Each rate-zero Port owns up to buffer_size resident packets, including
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
    ) -> None:
        if server not in SERVERS:
            raise ValueError(f"Scheduler type must be one of {', '.join(SERVERS)}.")
        server_type = SERVERS[server]
        self.env = env
        self.ports: list[Scheduler] = []
        self.egress_ports: list[Port] = []
        plain = ecn is None and pfc is None and credit is None
        for port, pool in enumerate(port_credits(credit, nports)):
            scheduler = server_type(
                env, port_rate, weights, flow_classes, zero_buffer=True, debug=debug,
                ecn=ecn, pfc=pfc, credit=pool,
            )
            name = f"{element_id}_{port}"
            if plain:
                buffer = Port(
                    env, rate=0, qlimit=buffer_size, zero_downstream_buffer=True,
                    element_id=name, debug=debug,
                )
                buffer.out = scheduler
            else:
                buffer = EgressBuffer(scheduler, buffer_size, name)
            self.egress_ports.append(buffer)
            self.ports.append(scheduler)
        self.demux = FIBDemux(outs=self.egress_ports)

    def put(self, packet: Packet) -> Any:
        """Return the selected output's admission result or None on a drop."""
        return self.demux.put(packet)
