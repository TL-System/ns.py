"""Run an eight-to-one RoCE incast with ECN marking and host-link PFC.

    sources[0] (16 Gbit/s) --+
            ...              +--> output (8 Gbit/s) --> destination
    sources[7] (16 Gbit/s) --+
    sources[i] <------------------- FIBDemux <--------- destination (ACKs)

"Incast" means that many hosts send to one at the same time. RoCE (RDMA over
Converged Ethernet) expects a network that does not drop packets. Priority flow
control (PFC) provides that: a port whose queue from one host grows too long
tells that host to pause. ECN (explicit congestion notification) marks packets
that find a long queue, but these senders have no congestion control to react.

Each host has 64,000 bytes to send, 512,000 in all, which the 8 Gbit/s output
needs 512 µs for. All eight flows finish between about 500 and 513 µs, each at
about 1 Gbit/s, an eighth of the link. Nothing is lost or sent twice.

    uv run python examples/roce.py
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
    """Connect fast hosts to one slower output and share one reverse link.

    `count` is the number of sending hosts and `size` the bytes that each one
    sends.
    """

    # Each input pauses at two waiting frames. Fixed-rate senders keep
    # their pacing rate even when the receiver echoes ECN.
    # PFC resumes a sender at one waiting frame (1000 bytes). ECN marks from
    # 2000 to 4000 bytes waiting.
    pfc = PFC(xoff=2000, xon=1000, buffer_capacity=6000, host_links=True)
    ecn = ECNRamp(kmin=2000, kmax=4000, pmax=1, capacity=count * 6000)

    # The bottleneck and the receiving host. The `Host` is a network card that
    # hands arriving packets to the endpoint registered for their flow.
    output = FIFOServer(env, 8e9, ecn=ecn, pfc=pfc)
    output.out = destination = Host(env, 8e9)
    sources = {i: Host(env, 16e9, pfc=pfc) for i in range(count)}

    # Replies go from the destination straight back to the host of their flow.
    destination.out = FIBDemux(ends=sources)
    senders = []

    # One flow per source host, with a sender and a matching receiver.
    for fid, host in sources.items():
        host.out = output
        flow = Flow(fid, fid, "receiver", size=size)
        sink = RoCESink(env, host=destination, size=size)
        sender = RoCEPacketGenerator(
            env,
            flow,
            host=host,
            mtu=1000,  # bytes per frame
            rto=100e-6,  # retransmission timeout in seconds
            sink=sink,
        )
        senders.append(sender)
    return senders


def report(sender: RoCEPacketGenerator) -> Generator[simpy.Event]:
    """Measure from the common start at zero through the last returning ACK."""
    yield sender.action
    elapsed = sender.env.now

    # Convert acknowledged application bytes to gigabits per second.
    goodput = 8 * sender.snd_una / elapsed / 1e9
    print(f"{sender.flow.fid:4}  {elapsed * 1e6:12.3f}  {goodput:12.3f}")


def main() -> None:
    env = simpy.Environment()
    senders = incast(env)

    # One reporting process per flow prints a line when that flow is done.
    print("Flow   Finish (µs)   Rate (Gbit/s)")
    for sender in senders:
        env.process(report(sender))

    # Run until no events are left, then check that all bytes arrived.
    env.run()
    assert all(sender.snd_una == sender.size for sender in senders)


if __name__ == "__main__":
    main()
