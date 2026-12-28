"""TCP with and without selective acknowledgments (SACK), when several packets of a window are lost.

    a --> 1 Gbit/s port with room for 20 packets --> 1 ms of wire --> b
    a <------------------------------ 1 ms of wire <----------------- b

The first window of 30 segments of 1,000 bytes reaches the port much faster than the port can send,
so seven of them are lost, and three more a round trip later. A plain ACK names only the first
missing byte. So Reno repairs one hole per round trip of about 2 ms, and needs from 4 ms to 22 ms for
all ten. With SACK the receiver also reports which data has arrived beyond the hole. The sender then
knows all holes at once, and nine of the ten are sent again between 4 ms and 4.4 ms.

The columns are the time at which all 200,000 bytes have arrived, the packets that the port dropped,
and the segments that were sent again.

Output:

    Reno         23.12 ms   10   10
    with SACK    15.09 ms   10   10

    uv run python examples/sack.py
"""

import simpy

from ns.flow.cc import TCPReno
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sack import SackSink, SackTCP
from ns.packet.tcp_sink import TCPSink
from ns.port.port import Port
from ns.port.wire import Wire


def run(name: str, *, sack: bool) -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    port = Port(env, 1e9, qlimit=20)
    a.out = port
    port.out = to_b = Wire(env, 1e-3)
    to_b.out = b
    b.out = back = Wire(env, 1e-3)
    back.out = a

    flow = Flow(0, "a", "b", size=200_000)
    cc = TCPReno(mss=1000, cwnd=30_000)
    b.receivers[0] = sink = SackSink(env, host=b) if sack else TCPSink(env, host=b)
    if sack:
        SackTCP(env, flow, cc, host=a)
    else:
        TCPPacketGenerator(env, flow, cc, host=a)

    # Step until everything has arrived.
    while sink.bytes_delivered < 200_000:
        env.step()
    again = port.packets_received - 200
    print(f"{name:9} {env.now * 1000:8.2f} ms {port.packets_dropped:4} {again:4}")


def main() -> None:
    run("Reno", sack=False)
    run("with SACK", sack=True)


if __name__ == "__main__":
    main()
