"""Run an eight-to-one RoCE incast with ECN marking and host-link PFC.

uv run --locked python examples/roce.py
"""

from collections.abc import Generator

import simpy

from ns.demux.fib_demux import FIBDemux
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer
from ns.scheduler.pfc import PFC


def incast(
    env: simpy.Environment,
    count: int = 8,
    size: int = 64_000,
) -> list[RoCEPacketGenerator]:
    """Connect fast hosts to one slower output and share one reverse link."""
    # Each input pauses at two waiting frames. Fixed-rate senders keep
    # their pacing rate even when the receiver echoes ECN.
    pfc = PFC(xoff=2000, xon=1000, buffer_capacity=6000, host_links=True)
    ecn = ECNRamp(kmin=2000, kmax=4000, pmax=1, capacity=count * 6000)
    output = FIFOServer(env, 8e9, ecn=ecn, pfc=pfc)
    output.out = destination = Host(env, 8e9)
    sources = {i: Host(env, 16e9, pfc=pfc) for i in range(count)}
    destination.out = FIBDemux(ends=sources)
    senders = []
    for fid, host in sources.items():
        host.out = output
        flow = Flow(fid, fid, "receiver", size=size)
        sink = RoCESink(env, host=destination, size=size)
        sender = RoCEPacketGenerator(
            env,
            flow,
            host=host,
            mtu=1000,
            rto=100e-6,
            sink=sink,
        )
        senders.append(sender)
    return senders


def report(sender: RoCEPacketGenerator) -> Generator[simpy.Event, None, None]:
    """Measure from the common start at zero through the last returning ACK."""
    yield sender.action
    elapsed = sender.env.now
    # Convert acknowledged application bytes to gigabits per second.
    goodput = 8 * sender.snd_una / elapsed / 1e9
    print(f"{sender.flow.fid:4}  {elapsed * 1e6:12.3f}  {goodput:12.3f}")


def main() -> None:
    env = simpy.Environment()
    senders = incast(env)
    print("Flow   Finish (µs)   Rate (Gbit/s)")
    for sender in senders:
        env.process(report(sender))
    env.run()
    assert all(sender.snd_una == sender.size for sender in senders)


if __name__ == "__main__":
    main()
