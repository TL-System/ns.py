"""One link, four senders in turn: how full do Reno, CUBIC, DCTCP and BBR keep the queue?

    sender (1 Gbit/s) --> queue, 100 Mbit/s --> wire, 2.5 ms --> receiver
          ^                                                         |
          +------------------- wire, 2.5 ms <-----------------------+

A round trip takes 5 ms, so 62.5 kB fill the path. The queue has room for another 62
packets of 1 kB. One flow sends for three seconds, each time with another congestion
control. All use SACK to repair losses.

Reno and CUBIC send more until the queue overflows. After a loss Reno halves its window,
and the queue has just enough in it to keep the link busy. CUBIC keeps 70 percent, so
the queue never becomes empty. DCTCP needs the help of the switch, which marks packets
from 12 waiting ones on. BBR measures the path and sends at that rate.

The throughput is that of the whole three seconds. The queue is sampled every millisecond
in the last two, when the start is over.

Output:

           throughput   dropped   queue: least  average  most (packets)
    Reno    99.6 Mbit/s         6              0       34    62
    CUBIC   99.6 Mbit/s         4             24       45    61
    DCTCP   97.2 Mbit/s         0              3        8    13
    BBR     98.2 Mbit/s        19              0        4    57

    uv run python examples/tcp_side_by_side.py
"""

from statistics import mean

import simpy

from ns.flow.bbr import BBR
from ns.flow.cc import TCPReno
from ns.flow.cubic import TCPCubic
from ns.flow.dctcp import DCTCP
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.tcp_sack import SackSink, SackTCP
from ns.port.wire import Wire
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer

RATE, MSS, PLACES = 100e6, 1000, 62


class Path:
    """The network above with one flow."""

    def __init__(self, control) -> None:
        self.env = env = simpy.Environment()
        a, b = Host(env, 1e9), Host(env, 1e9)

        # Only DCTCP asks for marks. For the others the ramp is a limit of 62 packets.
        ramp = ECNRamp(12 * MSS, 12 * MSS, pmax=1, capacity=PLACES * MSS)
        self.queue = FIFOServer(env, RATE, ecn=ramp)
        there, back = Wire(env, 2.5e-3), Wire(env, 2.5e-3)
        a.out, self.queue.out, there.out, b.out, back.out = self.queue, there, b, back, a

        b.receivers[0] = self.sink = SackSink(env, host=b)
        self.control = control
        SackTCP(env, Flow(0, "a", "b", size=10**9), control, host=a)


CONTROLS = {
    "Reno": lambda: TCPReno(mss=MSS, cwnd=10 * MSS),
    "CUBIC": lambda: TCPCubic(mss=MSS, cwnd=10 * MSS),
    "DCTCP": lambda: DCTCP(mss=MSS, cwnd=10 * MSS),
    "BBR": lambda: BBR(mss=MSS),
}


def main() -> None:
    print("       throughput   dropped   queue: least  average  most (packets)")
    for name, control in CONTROLS.items():
        path = Path(control())
        path.env.run(until=1)
        queue = []
        for ms in range(1000, 3000):
            path.env.run(until=(ms + 1) * 1e-3)
            queue.append(path.queue.total_packets())
        rate = path.sink.bytes_delivered * 8 / 3 / 1e6
        print(
            f"{name:6} {rate:5.1f} Mbit/s {path.queue.packets_dropped:9} {min(queue):14}"
            f" {mean(queue):8.0f} {max(queue):5}"
        )


if __name__ == "__main__":
    main()
