"""What if TCP gave up less after a loss? A congestion control of your own, beside Reno.

    gentle --+
             +--> queue, 10 Mbit/s, 40 packets --> wire, 10 ms --> receiver
    Reno ----+

`LossBasedCongestionControl` already has slow start, fast recovery and timeouts. A
subclass says how the window grows when no packet is lost, and how much a loss takes
away. `Gentle` grows as Reno does, by one segment per round trip, and a loss takes an
eighth of the window and not a half.

Alone on the link, both use it well. Together they lose packets at the same moments, and
Gentle gives up less each time. So it gets most of the link, at the expense of Reno. A
new congestion control needs this test before anything else.

Output:

    TCPReno   9.99 Mbit/s

    Gentle    9.99 Mbit/s

    Gentle    7.84 Mbit/s
    TCPReno   2.05 Mbit/s


    uv run python examples/own_congestion_control.py
"""

import simpy

from ns.demux.fib_demux import FIBDemux
from ns.flow.cc import LossBasedCongestionControl, TCPReno
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.port.port import Port
from ns.port.wire import Wire


class Gentle(LossBasedCongestionControl):
    """Add one segment per round trip. After a loss, keep seven eighths."""

    beta = 1 / 8  # The part of the window that a loss takes away.

    def _congestion_avoidance_ack(self, rtt, current_time, acknowledged_bytes):
        # A window of bytes is acknowledged in one round trip. Add a whole
        # segment then: for a part of one, the sender makes a tiny packet.
        self.ca_credit += acknowledged_bytes
        if self.ca_credit >= self.cwnd:
            self.ca_credit -= self.cwnd
            self.cwnd += self.mss


def run(*controls) -> tuple[simpy.Environment, list, list[TCPSink]]:
    """Connect one sender for each congestion control to the link."""
    env = simpy.Environment()
    port, there, back = Port(env, 10e6, qlimit=40), Wire(env, 0.01), Wire(env, 0.01)
    receiver = Host(env, 1e9)
    port.out, there.out, receiver.out = there, receiver, back

    senders, windows, sinks = {}, [], []
    for flow_id, control in enumerate(controls):
        senders[flow_id] = host = Host(env, 1e9)
        host.out = port
        sinks.append(TCPSink(env, host=receiver))
        receiver.receivers[flow_id] = sinks[-1]
        windows.append(control(mss=1000, cwnd=2000, ssthresh=20_000))
        TCPPacketGenerator(env, Flow(flow_id, flow_id, "b"), windows[-1], host=host)
    back.out = FIBDemux(ends=senders)  # Each ACK to the host of its flow.
    return env, windows, sinks


def main() -> None:
    for controls in ((TCPReno,), (Gentle,), (Gentle, TCPReno)):
        env, _, sinks = run(*controls)
        env.run(until=60)
        for control, sink in zip(controls, sinks, strict=True):
            print(f"{control.__name__:8} {sink.bytes_delivered * 8 / 60 / 1e6:5.2f} Mbit/s")
        print()


if __name__ == "__main__":
    main()
