"""What if the data is not ready at the start? An application that writes now and then.

    application --> TCP --> queue, 10 Mbit/s --> wire, 5 ms --> receiver

By default a flow has all its bytes at the start. With `arrival_dist` and `size_dist` the
application writes: here 20 kB every 50 ms, five times, as a video or a log would.

20 kB take 16 ms on the link, and the last bit another 5 ms on the wire: 21 ms. The first
write takes longer, because the window starts with two segments and grows with the ACKs.
Afterwards it is large enough for a whole write. The link is idle most of the time.

Output:

    write   at      complete after
        0   50 ms       42.2 ms
        1  100 ms       21.0 ms
        2  150 ms       21.0 ms
        3  200 ms       21.0 ms
        4  250 ms       21.0 ms

    uv run python examples/application_writes.py
"""

import simpy

from ns.flow.cc import TCPReno
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.port.port import Port
from ns.port.wire import Wire

WRITE, EVERY, WRITES = 20_000, 0.05, 5


def main() -> None:
    env = simpy.Environment()
    a, b = Host(env, 1e9), Host(env, 1e9)
    port, there, back = Port(env, 10e6), Wire(env, 5e-3), Wire(env, 5e-3)
    a.out, port.out, there.out, b.out, back.out = port, there, b, back, a

    flow = Flow(
        0,
        "a",
        "b",
        size=WRITES * WRITE,
        arrival_dist=lambda: EVERY,
        size_dist=lambda: WRITE,
    )
    b.receivers[0] = sink = TCPSink(env, host=b)
    TCPPacketGenerator(env, flow, TCPReno(mss=1000, cwnd=2000), host=a)

    print("write   at      complete after")
    written = 0
    while written < WRITES:
        env.step()
        if sink.bytes_delivered >= (written + 1) * WRITE:
            begin = (written + 1) * EVERY  # The first write comes after one interval.
            print(f"{written:5} {begin * 1e3:4.0f} ms {(env.now - begin) * 1e3:10.1f} ms")
            written += 1


if __name__ == "__main__":
    main()
