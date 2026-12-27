"""Selective repeat against Go-back-N: how many bytes are sent again after three lost frames.

    a (8 Gbit/s) --> wire (10 us, loses 3 frames) --> b
    a <------------- wire (10 us) <------------------ b

RoCE is remote memory access over Ethernet. With Go-back-N, the receiver rejects everything
after a gap, so the sender goes back to the missing byte and sends all that follows again. With
selective recovery (`SelectiveRoCE`), the receiver keeps what arrives after a gap and says
which frames it has, and the sender repeats only the missing ones, when its timer expires.

The flow is 100 frames of 1000 bytes, and each takes 1 us to send. A round trip is about
21 us, so about 21 frames are in flight when the sender hears of a loss. Go-back-N should send
about that many again for each loss (some 60 to 70 in all), selective recovery exactly 3.

The table shows the repeated frames and bytes, the timeouts and the finish time. Selective
recovery sends far less, but it is slightly slower here: it may send at most 64 frames past a
gap and only repairs after a 100 us timeout, while Go-back-N reacts to the NACK ("I miss this
byte") at once.

Output:

    recovery   frames again  bytes again  timeouts  finish (us)
    Go-back-N            69        69000         0        189.1
    selective             3         3000         1        197.2

    uv run python examples/selective_roce.py
"""

import simpy

from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.roce_generator import RoCEPacketGenerator, SelectiveRoCE
from ns.packet.roce_sink import RoCESink, SelectiveRoCESink
from ns.port.wire import Wire

SIZE = 100_000  # bytes in the flow
LOST = (10_000, 40_000, 70_000)  # first byte of each frame that is lost once


def run(selective: bool) -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    lost = set()

    def lose_once(packet_id: int) -> float:
        """Lose the first copy of three chosen frames."""
        if packet_id in LOST and packet_id not in lost:
            lost.add(packet_id)
            return 1.0
        return 0.0

    # 10 us of wire each way; only data frames can be lost.
    a.out = data = Wire(env, 10e-6, loss_dist=lose_once)
    data.out = b
    b.out = replies = Wire(env, 10e-6)
    replies.out = a

    flow = Flow(0, "a", "b", size=SIZE)
    if selective:
        sink = SelectiveRoCESink(env, host=b, size=SIZE, mtu=1000)
        sender = SelectiveRoCE(env, flow, host=a, sink=sink, rto=100e-6)
    else:
        sink = RoCESink(env, host=b, size=SIZE)
        sender = RoCEPacketGenerator(env, flow, host=a, mtu=1000, rto=100e-6, sink=sink)

    # Count the bytes of every frame that the sender builds, first copies and repeats.
    sent = []
    sender.on_frame = lambda packet: sent.append(packet.size)

    env.run(until=sender.action)
    name = "selective" if selective else "Go-back-N"
    print(
        f"{name:9}  {sender.retransmissions:12}  {sum(sent) - SIZE:11.0f}  "
        f"{sender.timeouts:8}  {env.now * 1e6:11.1f}"
    )


def main() -> None:
    print("recovery   frames again  bytes again  timeouts  finish (us)")
    run(selective=False)
    run(selective=True)


if __name__ == "__main__":
    main()
