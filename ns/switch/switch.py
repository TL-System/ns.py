"""Packet switches with bounded FIFO or scheduled egress queues.

An egress is one output of a switch. `SimplePacketSwitch` sends the packets of
each output in the order they arrived:

                       +--> egress_ports[0] --> ports[0] ----> ports[0].out
    put() --> demux ---+
              (FIB)    +--> egress_ports[1] --> ports[1] ----> ports[1].out

In the plain case `egress_ports[i]` and `ports[i]` are one and the same `Port`.
With ECN, PFC, credits or telemetry, `egress_ports[i]` is the buffer's counts
(a `PortStats`) and `ports[i]` a `FIFOServer`, which decides packet by packet
when to send, as these mechanisms need. `FairPacketSwitch`, for other
disciplines, lives in `ns.switch.fair`.
"""

from typing import Any

import simpy

from ns.demux.fib_demux import FIBDemux
from ns.packet.packet import Packet
from ns.port.port import Port, PortStats
from ns.scheduler.base import Classifier, by_flow
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer
from ns.scheduler.pfc import PFC
from ns.switch.fair import FairPacketSwitch as FairPacketSwitch  # noqa: PLC0414 (public here too)
from ns.switch.fair import PortCredits, port_credits


class SimplePacketSwitch:
    """Route by flow ID to one FIFO per output at port_rate bits/s.

    Each of the nports outputs holds up to buffer_size packets including
    service. None allows unlimited residency and zero admits nothing.
    Connect ports[i].out and read resident counts on egress_ports[i].

    With ECN, PFC, credits or telemetry, a FIFOServer chooses when to start service.
    Give a credit list with None for host-facing outputs.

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
    element_id: str
        name of the switch, used in the names of its outputs. Defaults to "".
    debug: bool
        whether to print debugging messages. Defaults to False.
    ecn: ECNRamp or None
        marking rule of every output. None (the default) marks nothing.
    pfc: PFC or None
        flow control toward the senders. None (the default) pauses nobody.
    credit: Credit, list or None
        credits of the outgoing links. None (the default) uses no credits.
    telemetry: bool
        whether outputs stamp HPCC data packets. Defaults to False.
    flow_classes: function
        maps a packet to its class, used by the FIFOServer outputs only.
        Defaults to the flow ID.
    trim: bool
        whether to build FIFOServer outputs so that they can trim packets. Call
        `set_trim` on each afterwards. Defaults to False.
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
        telemetry: bool = False,
        flow_classes: Classifier = by_flow,
        trim: bool = False,
    ) -> None:
        self.env = env

        # Without any mechanism, the cheaper one-event `Port` does the job.
        if ecn is None and pfc is None and credit is None and not telemetry and not trim:
            self.ports = self.egress_ports = [
                Port(
                    env, port_rate, qlimit=buffer_size, element_id=f"{element_id}_{i}", debug=debug
                )
                for i in range(nports)
            ]

        # Otherwise build a scheduler and a buffer per output.
        else:
            self.ports: list[Port | FIFOServer] = []
            self.egress_ports: list[PortStats] = []
            for i, pool in enumerate(port_credits(credit, nports)):
                output = FIFOServer(
                    env,
                    port_rate,
                    flow_classes,
                    zero_buffer=True,
                    debug=debug,
                    ecn=ecn,
                    pfc=pfc,
                    credit=pool,
                    telemetry=telemetry,
                )
                self.ports.append(output)

                # The buffer limits and counts what the scheduler holds.
                name = f"{element_id}_{i}"
                self.egress_ports.append(output.set_buffer(buffer_size, name))

        # Arrivals are routed to the output buffers.
        self.demux = FIBDemux(outs=self.egress_ports)

    def put(self, packet: Packet) -> Any:
        """Route through the current demux and return the admission result."""
        return self.demux.put(packet)
