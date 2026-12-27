"""DCQCN on two RoCE senders: the rates fall when the link is shared and recover after.

    sender 0 (8 Gbit/s) --+
                          +--> queue (8 Gbit/s, ECN) --> destination
    sender 1 (8 Gbit/s) --+
    senders <---------------- FIBDemux <---------------- destination (ACKs)

RoCE is remote memory access over Ethernet, and DCQCN is its congestion control. It sets a
sending rate, not a window. A switch marks packets when its queue is long (ECN, explicit
congestion notification), the receiver echoes the marks on its ACKs, and the sender cuts its
rate. Without new marks a timer moves the rate back toward its earlier value, then raises it.

The senders start at 8 Gbit/s each, twice what the link takes. Flow 1 has 1,000,000 bytes and
flow 0 has 4,000,000, so flow 1 finishes first and flow 0 then has the link alone.

The table shows both rates and the waiting packets at the queue. The queue passes the 20,000
byte mark within tens of microseconds. The first cuts are deep (to the 0.10 Gbit/s floor at 100 us),
because the estimate of congestion starts at its maximum and the frames already queued keep
bringing marks. The timers then raise both rates, new marks cut them again, and the two stay
equal. After flow 1 is done, flow 0 climbs back to 8 Gbit/s. No frame is lost or sent twice.

Output:

               rate (Gbit/s)
    time (us)  flow 0  flow 1  packets waiting
          1    8.00    8.00       0
         10    8.00    8.00       9
         50    2.05    2.05      44
        100    0.10    0.10       0
        500    6.15    6.15      21
       1000    4.32    4.32       1
       1500    3.59    3.59      24
       2000    3.21    3.21       0
       2500    4.34    done       0
       3000    5.92    done       0
       4000    8.00    done       0
       5000    8.00    done       0
    retransmitted frames: 0

    uv run python examples/dcqcn.py
"""

from collections.abc import Generator

import simpy

from ns.demux.fib_demux import FIBDemux
from ns.flow.dcqcn import DCQCN
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer


def main() -> None:
    env = simpy.Environment()

    # Two senders, one receiver, all with 8 Gbit/s cards (one byte per nanosecond).
    hosts = {i: Host(env, 8e9) for i in range(2)}
    destination = Host(env, 8e9)

    # The shared link marks every packet that brings the waiting bytes to 20,000 or more.
    ramp = ECNRamp(kmin=20_000, kmax=20_000, pmax=1, capacity=1_000_000)
    queue = FIFOServer(env, 8e9, ecn=ramp)
    queue.out = destination

    # ACKs, which echo the marks, go straight back to the host of their flow.
    destination.out = FIBDemux(ends=hosts)

    senders = []
    for fid, size in ((0, 4_000_000), (1, 1_000_000)):
        hosts[fid].out = queue
        sink = RoCESink(env, host=destination, size=size)

        # Faster timers than the defaults, so that the whole story fits in 6 ms. `rp_timer_ns`
        # is the time between two rate increases. The first 5 after a cut only go back toward the
        # old rate. The next one raises the goal by `ai_rate`, all later ones by `hai_rate` (bits/s).
        cc = DCQCN(
            8e9,
            rp_timer_ns=55_000,
            fast_recovery_times=5,
            ai_rate=200_000_000,
            hai_rate=200_000_000,
        )
        flow = Flow(fid, fid, "receiver", size=size)
        senders.append(
            RoCEPacketGenerator(env, flow, host=hosts[fid], mtu=1000, rto=1e-3, cc=cc, sink=sink)
        )

    def report() -> Generator[simpy.Event]:
        """Print both rates and the queue at chosen times, in microseconds."""
        for us in (1, 10, 50, 100, 500, 1000, 1500, 2000, 2500, 3000, 4000, 5000):
            yield env.timeout(us * 1e-6 - env.now)
            columns = []
            for sender in senders:
                done = sender.snd_una == sender.size
                columns.append("done" if done else f"{sender.rate / 1e9:.2f}")
            print(f"{us:7}  {columns[0]:>6}  {columns[1]:>6}  {queue.total_packets():6}")

    print("           rate (Gbit/s)")
    print("time (us)  flow 0  flow 1  packets waiting")
    env.process(report())
    env.run()
    print("retransmitted frames:", sum(s.retransmissions for s in senders))


if __name__ == "__main__":
    main()
