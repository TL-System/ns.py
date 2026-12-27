"""One lost segment on a long path: how TCP CUBIC and TCP Reno get their window back.

    sender --> port (10 Mbit/s) --> wire (100 ms) --> sink
    sender <------------------------ wire (100 ms) <-- sink

The congestion window is how many bytes may be sent but not yet acknowledged. A loss shrinks it.
Reno halves it and then adds one segment per round trip (RTT), so on a long path it climbs
slowly. CUBIC keeps 0.7 of it and then follows a cubic curve of the time since the loss: fast at
first, flat near the window where the loss happened, then faster and faster to find new room.
The curve depends on seconds, not on round trips.

The path holds 10 Mbit/s x 200 ms = 250,000 bytes, or 250 segments of 1000 bytes, and both senders
start with that window. One segment is lost in the first second. Reno drops to about 125 segments
and gains 5 per second (one per 0.2 s round trip): about 25 seconds back to 250.

CUBIC drops to about 175. Its curve, t seconds after the recovery, is 250 + 0.4 x (t - K)^3
segments (0.4 is a constant of CUBIC). It starts at 175 if K = cbrt((250 - 175) / 0.4) = 5.7, so
it is back at 250 after 5.7 seconds.

The table shows each window every 2 seconds. CUBIC is back near 250 at 4 to 8 seconds, stays
flat there, and then accelerates, while Reno climbs by 10 segments every 2 seconds. The port's
queue has no limit, so windows above 250 only wait there and nothing else is lost.

Output:

    time (s)  Reno (segments)  CUBIC (segments)
           2              130               213
           4              140               245
           6              150               251
           8              160               253
          10              170               268
          12              180               316
          14              190               416

    uv run python examples/cubic.py
"""

from collections.abc import Generator

import simpy

from ns.flow.cc import CongestionControl, TCPReno
from ns.flow.cubic import TCPCubic
from ns.flow.flow import Flow
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.port.port import Port
from ns.port.wire import Wire

MSS = 1000  # bytes per segment
WINDOW = 250 * MSS  # bytes in flight at the start: what the path holds


def run(cc: CongestionControl) -> list[int]:
    env = simpy.Environment()
    lost = []

    def lose_once(packet_id: int) -> float:
        """Lose the segment that starts at byte 500,000, the first time only."""
        if packet_id == 500_000 and not lost:
            lost.append(env.now)
            return 1.0
        return 0.0

    # Data: a 10 Mbit/s port, then 100 ms of wire. ACKs: 100 ms back.
    port = Port(env, 10e6, qlimit=None)
    forward = Wire(env, 0.1, loss_dist=lose_once)
    back = Wire(env, 0.1)
    sink = TCPSink(env)

    sender = TCPPacketGenerator(env, Flow(0, "a", "b"), cc)
    sender.out, port.out, forward.out = port, forward, sink
    sink.out, back.out = back, sender

    windows = []

    def sample() -> Generator[simpy.Event]:
        """Write down the window, in whole segments, every 2 seconds."""
        while True:
            yield env.timeout(2)
            windows.append(int(cc.cwnd) // MSS)

    env.process(sample())
    env.run(until=15)
    return windows


def main() -> None:
    # The threshold equals the first window, so both skip slow start.
    reno = run(TCPReno(mss=MSS, cwnd=WINDOW, ssthresh=WINDOW))
    cubic = run(TCPCubic(mss=MSS, cwnd=WINDOW, ssthresh=WINDOW))

    print("time (s)  Reno (segments)  CUBIC (segments)")
    for i, (r, c) in enumerate(zip(reno, cubic)):
        print(f"{2 * (i + 1):8}  {r:15}  {c:16}")


if __name__ == "__main__":
    main()
