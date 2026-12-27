"""DCQCNSource: packets paced by saved credit, and slowed by congestion notifications.

    source (8 Gbit/s) --> port --> destination
    source <------------- FIBDemux <--------- destination (CNPs)

The source has a rate in bits/s, not a window. On every tick (here 1 us, the time to send
1000 bytes at 8 Gbit/s) it earns that rate's worth of bits, and it sends a packet when it has
saved enough for one, at most one per tick. This is a token bucket. When a switch marks a
packet, the receiver returns a CNP (congestion notification packet) and the source cuts its
rate. It never resends lost data.

At 3 Gbit/s each tick earns 3000 bits and a packet costs 8000. Counting the tick at time 0,
the saved bits first reach 8000 on tick 2 (9000, 1000 left over), then on tick 5 (10,000), then
on tick 7 (8000, nothing left), and the pattern repeats every 8 ticks: 3 packets per 8 us.
The first output line lists those ticks. The table then sends 200,000 bytes at 8 Gbit/s into a
4 Gbit/s port. With a CNP for every marked packet the source gets many of them and slows far
down, so it needs longer. With at most one CNP per 50 us (`cnp_interval`) two cuts are enough.

Output:

    ticks that sent (us): [2, 5, 7, 10, 13, 15, 18, 21]

    CNP limit (us)  CNPs  lowest Gbit/s  last sent (us)
                 0    17           0.10            1273
                50     2           2.40             587

    uv run python examples/dcqcn_source.py
"""

from collections.abc import Generator

import simpy

from ns.demux.fib_demux import FIBDemux
from ns.flow.dcqcn import DCQCN
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.dcqcn_source import DCQCNSink, DCQCNSource
from ns.packet.packet import Packet
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer


class Departures:
    """Note when each packet leaves the host, then pass it on."""

    def __init__(self, env: simpy.Environment, out: DCQCNSink) -> None:
        self.env, self.out = env, out
        self.times: list[float] = []

    def put(self, packet: Packet) -> None:
        self.times.append(self.env.now)
        self.out.put(packet)


def pacing() -> None:
    """A source at 3 Gbit/s on a tick of 1 us: which ticks send a packet?"""
    env = simpy.Environment()
    host, destination = Host(env, 8e9), Host(env, 8e9)
    sink = DCQCNSink(env, host=destination)
    host.out = tap = Departures(env, sink)

    cc = DCQCN(8e9, rate=3e9)  # it starts at 3 Gbit/s; the top rate is 8 Gbit/s
    DCQCNSource(env, Flow(0, "a", "b", size=8000), cc, host=host, mtu=1000, sink=sink)
    env.run()

    # A packet leaves the host 1 us after its tick, the time to send it at 8 Gbit/s.
    print("ticks that sent (us):", [round(t * 1e6 - 1) for t in tap.times])


def congested(cnp_interval: float) -> None:
    """One source at 8 Gbit/s into a 4 Gbit/s port that marks packets."""
    env = simpy.Environment()
    host, destination = Host(env, 8e9), Host(env, 8e9)
    ramp = ECNRamp(kmin=4000, kmax=4000, pmax=1, capacity=1_000_000)
    port = FIFOServer(env, 4e9, ecn=ramp)
    host.out, port.out = port, destination

    # The receiver answers a marked packet with a CNP, which goes straight back.
    destination.out = FIBDemux(ends={0: host})
    sink = DCQCNSink(env, host=destination, cnp_interval=cnp_interval)
    cc = DCQCN(8e9)
    source = DCQCNSource(env, Flow(0, "a", "b", size=200_000), cc, host=host, mtu=1000, sink=sink)

    rates = []

    def watch() -> Generator[simpy.Event]:
        """Note the rate every microsecond while the source is sending."""
        while True:
            rates.append(cc.rate)
            yield env.timeout(1e-6)

    env.process(watch())
    env.run(until=source.action)
    finish, lowest = env.now, min(rates)
    columns = f"{cnp_interval * 1e6:14.0f}  {sink.cnps_sent:4}  {lowest / 1e9:13.2f}"
    print(f"{columns}  {finish * 1e6:14.0f}")


def main() -> None:
    pacing()

    print("\nCNP limit (us)  CNPs  lowest Gbit/s  last sent (us)")
    congested(0)
    congested(50e-6)


if __name__ == "__main__":
    main()
