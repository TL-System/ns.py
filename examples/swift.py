"""Swift: the window follows the delay, so it shrinks and grows as other traffic comes and goes.

    sender (8 Gbit/s) --+
                        +--> queue (4 Gbit/s) --+--> receiver --(replies)--> sender
    other (8 Gbit/s) ---+                       +--> sink (the other traffic)

Swift measures how long each packet spends in the network (the "fabric delay": the round-trip
time without the wait at the receiver) and compares it with a target. Below the target the
window grows by one packet per round trip. Above it the window shrinks in proportion to the
excess, at most once per round trip. No switch help and no lost packets are needed.

The target is 8,000 ns plus 1,000 ns for each of the 2 forward links: 10,000 ns. Alone, the
sender can have the full 4 Gbit/s, or 100,000 bytes per 200 us. From 500 to 1,500 us the other
host sends 2 Gbit/s through the same queue, which leaves 50,000 bytes per 200 us.

The table shows the smoothed delay, the window in packets, the waiting packets and the bytes
delivered since the row above (200 us, but only 100 us in the first row, where 50,000 is the most).
The first window of 16 packets makes too much delay, and the window falls. When the other traffic
starts, the delay jumps above the target and the window falls again, and after it stops the window
and the throughput come back.

Output:

    time (us)  fabric delay (ns)  window (packets)  waiting  delivered in this interval
          100              15188              3.16        2       49000
          300              10003              5.17        3      100000
          500              10000              6.55        4      100000
          700              13290              1.94        2       52000
          900              13947              3.24        5       51000
         1100              10044              4.91        5       50000
         1300               8509              2.34        0       48000
         1500              14519              2.45        3       52000
         1700              10045              5.13        3       96000
         1900              10001              5.14        3      100000
    target delay (ns): 10000

    uv run python examples/swift.py
"""

import simpy

from ns.demux.fib_demux import FIBDemux
from ns.flow.flow import Flow
from ns.flow.swift import Swift
from ns.host.host import Host
from ns.packet.constant import ConstantSource
from ns.packet.roce_sink import SwiftSink
from ns.packet.sink import PacketSink
from ns.packet.swift import SwiftRoCE
from ns.scheduler.fifo import FIFOServer


def main() -> None:
    env = simpy.Environment()

    # The sender (8 Gbit/s card) and a second host share one 4 Gbit/s output.
    sender_host, other = Host(env, 8e9), Host(env, 8e9)
    receiver = Host(env, 8e9)
    queue = FIFOServer(env, 4e9)
    sender_host.out = other.out = queue

    # The second host's packets (flow 1) end in a plain sink behind the queue.
    cross = PacketSink(env)
    queue.out = FIBDemux(ends={0: receiver, 1: cross})
    receiver.out = sender_host

    # Cross traffic: 1000 bytes every 4 us, which is 2 Gbit/s, half the output, from 500 to
    # 1,500 us.
    ConstantSource(other, 1000, 4e-6, initial_delay=500e-6, finish=1500e-6, flow_id=1)

    # The path has two forward links, so each adds 1,000 ns to the base target.
    size = 2_000_000  # bytes
    flow = Flow(0, 0, "rx", size=size, path=[0, "switch", "rx"])

    # The receiving card reads frames at 8 Gbit/s, so its buffer is not the limit here.
    sink = SwiftSink(env, host=receiver, size=size, rx_service_rate=8e9)

    cc = Swift(initial_cwnd=16, base_target_ns=8000)
    sender = SwiftRoCE(env, flow, host=sender_host, mtu=1000, rto=1e-3, cc=cc, sink=sink)

    print("time (us)  fabric delay (ns)  window (packets)  waiting  delivered in this interval")
    before = 0
    for us in range(100, 2100, 200):
        env.run(until=us * 1e-6)
        got = sender.snd_una - before
        before = sender.snd_una
        print(
            f"{us:9}  {cc.smoothed_delay_ns:17}  {cc.cwnd:16.2f}  {queue.total_packets():7}"
            f"  {got:10}"
        )

    env.run()
    print("target delay (ns):", cc.target_delay)


if __name__ == "__main__":
    main()
