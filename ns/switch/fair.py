"""Packet switches with one bounded buffer and scheduler per egress.

An egress is one output of a switch, the sending side of a link. A switch here
is made of three kinds of parts that exist on their own elsewhere in ns.py: a
demultiplexer that picks the output by looking up the flow, a buffer per output
that counts and limits what is inside, and a scheduler per output that decides
what to send next.

                          egress_ports[0]        ports[0]
                       +--> [ buffer ] --------> [ scheduler ] ----> ports[0].out
    put() --> demux ---+
              (FIB)    +--> [ buffer ] --------> [ scheduler ] ----> ports[1].out
                          egress_ports[1]        ports[1]

The buffer is a `PortStats`: it holds counts and limits, while the packets queue
in the scheduler. A packet keeps its place in the buffer until it has been
serialized.
"""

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
    """Give the credit setting of each output: one `Credit` or None per port.

    A single setting applies to all ports. An output facing a host returns input
    credits but spends none, so its entry in a list is None.
    """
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

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    nports: int
        number of output ports.
    port_rate: float
        rate of every output link in bits/s.
    buffer_size: int or None
        most resident packets per output. None is unlimited.
    weights: list or dict
        what the scheduler needs per class: weights, priorities or vticks.
    server: str
        the discipline: "SP", "DRR", "WRR", "WFQ" or "VirtualClock".
    flow_classes: function
        maps a packet to its class. Defaults to the flow ID.
    element_id: str
        name of the switch, used in the names of its buffers. Defaults to "".
    debug: bool
        whether to print drops and service starts. Defaults to False.
    ecn: ECNRamp or None
        marking rule of every output. None (the default) marks nothing.
    pfc: PFC or None
        flow control toward the senders. None (the default) pauses nobody.
    credit: Credit, list or None
        credits of the outgoing links. None (the default) uses no credits.
    telemetry: bool
        whether outputs stamp HPCC data packets. Defaults to False.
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

        # `ports` are the schedulers, `egress_ports` the buffers in front.
        self.env = env
        self.ports: list[Scheduler] = []
        self.egress_ports: list[PortStats] = []

        for port, pool in enumerate(port_credits(credit, nports)):
            # `zero_buffer=True` because the switch's buffer, attached below,
            # does the limiting.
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

            # Give the scheduler its buffer, named after switch and port.
            self.ports.append(scheduler)
            name = f"{element_id}_{port}"
            self.egress_ports.append(scheduler.set_buffer(buffer_size, name))

        # Arrivals are routed to the buffers, which pass them on.
        self.demux = FIBDemux(outs=self.egress_ports)

    def put(self, packet: Packet) -> Any:
        """Route through the current demux and return the admission result."""
        return self.demux.put(packet)
