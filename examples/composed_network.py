"""A finite Reno flow recovers congestion through a shaped, slow data path.

    sender --> shaper --> bottleneck --> data_wire --> receiver
       ^                                                  |
       +------------------- ack_wire <--------------------+

The sender has 1001 bytes: three segments of 300 and a tail of 101. The first
printed line, at 0.3 s, reports 2 drops at the bottleneck and 600 bytes
delivered. The second, at 5 s, reports all 1001 bytes delivered and
acknowledged, after the two lost segments have been sent again.

    uv run python examples/composed_network.py

No randomness, sockets, display, or command-line configuration is required.
"""

import simpy

from ns.flow.cc import TCPReno
from ns.flow.flow import Flow
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.port.monitor import PortMonitor
from ns.port.port import Port
from ns.port.wire import Wire
from ns.shaper.token_bucket import TokenBucketShaper


def main():
    env = simpy.Environment()

    # The flow (ID 7) and its endpoints. No new data is sent after 0.5 s. MSS,
    # the largest segment, and cwnd, the first window, are in bytes.
    flow = Flow(7, "source", "receiver", size=1001, finish_time=0.5)
    sender = TCPPacketGenerator(env, flow, TCPReno(mss=300, cwnd=1200))
    receiver = TCPSink(env)

    # Data: sender -> shaper -> bottleneck -> propagation -> receiver.
    # Tokens are bytes; 1200 bits/s replenishes 150 bytes/s. The full bucket
    # initially admits all three 300-byte segments and the 101-byte tail.
    shaper = TokenBucketShaper(env, rate=1200, bucket_size=1001)

    # This capacity includes service. Only two initial segments fit, so the
    # third segment and tail drop and must return as fresh TCP attempts.
    bottleneck = Port(env, rate=24000, qlimit=600, limit_bytes=True)

    # 10 ms of propagation each way, and a sample of the queue every 50 ms,
    # counting the packet being sent.
    data_wire = Wire(env, lambda: 0.01)
    ack_wire = Wire(env, lambda: 0.01)
    monitor = PortMonitor(env, bottleneck, lambda: 0.05, True)

    # The data path, then the way back for the ACKs.
    sender.out = shaper
    shaper.out = bottleneck
    bottleneck.out = data_wire
    data_wire.out = receiver
    receiver.out = ack_wire
    ack_wire.out = sender

    # Stop early to see the damage of the first burst.
    env.run(until=0.3)
    print(
        f"Initial burst: {bottleneck.packets_dropped} drops; "
        f"{receiver.bytes_delivered} of {flow.size} application bytes delivered."
    )

    # New sends end at .5 s. Already-sent bytes still recover after that time.
    # A timeout at 1.22 s sends the third segment again, and it waits for tokens
    # until 2 s. Its ACK at 2.12 s shows that the tail is missing too, and the
    # sender sends the tail at once.
    env.run(until=5)

    # Everything arrived, nothing is in flight or queued, and the retransmission
    # timer is off.
    assert receiver.bytes_delivered == sender.last_ack == flow.size
    assert sender.bytes_in_flight == bottleneck.byte_size == 0
    assert monitor.sizes[-1] == monitor.sizes_byte[-1] == 0
    assert sender.timer is not None
    assert sender.timer.stopped
    print(
        f"Recovery: {receiver.bytes_delivered} bytes delivered and acknowledged; "
        f"bottleneck peak {max(monitor.sizes_byte)} bytes, final queue empty."
    )


if __name__ == "__main__":
    main()
