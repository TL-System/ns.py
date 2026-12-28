"""Relay a locally configured client/server through two 0.1-second wires.

    client <--> ProxyPacketGenerator --> wire1_downstream --> ProxySink <--> server
                        ^                                         |
                        +----------- wire2_upstream <-------------+

The client and the server are real programs, and the packets carry their bytes.
A client connects to `listen_port` on this machine instead of to the server. What
it sends crosses a simulated wire before the second proxy passes it on, and the
replies cross the other wire. So a round trip takes at least 0.2 s more than a
direct connection.

Start the server first, then this proxy, then the client, each in its own
terminal. For example, with the TCP echo programs next to this file:

    uv run python examples/real_traffic/tcp_echo_server.py 10000
    uv run python examples/real_traffic/proxy.py 5000 localhost 10000 tcp
    uv run python examples/real_traffic/tcp_echo_client.py localhost 5000

All four arguments of the proxy are required. It closes its sockets even when
the simulation is interrupted, and uses a plain SimPy Environment, which the
proxies keep in step with the clock on the wall. See
docs/content/docs/emulation.mdx.
"""

import argparse

import simpy

from ns.packet.proxy_generator import ProxyPacketGenerator
from ns.packet.proxy_sink import ProxySink
from ns.port.wire import Wire


def delay_dist():
    """Network wires experience a constant propagation delay of 0.1 seconds."""
    return 0.1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("listen_port", help="The port this process will listen on.", type=int)
    parser.add_argument("server_host", help="The remote host to connect to.")
    parser.add_argument("server_port", help="The remote port to connect to.", type=int)
    parser.add_argument("protocol", help="'tcp' or 'udp'", type=str)
    args = parser.parse_args()
    env = simpy.Environment()

    # One wire for each direction.
    wire1_downstream = Wire(env, delay_dist)
    wire2_upstream = Wire(env, delay_dist)

    # The side that faces the client listens for it. `packet_size` is the most
    # bytes that one TCP read, and so one packet, can hold.
    client = ProxyPacketGenerator(
        env,
        "ProxyPacketGenerator",
        packet_size=40960,
        listen_port=int(args.listen_port),
        protocol=str(args.protocol),
        debug=False,
    )

    # The side that faces the server connects to it, once for each client flow.
    server = ProxySink(
        env,
        "ProxySink",
        packet_size=40960,
        destination=(args.server_host, int(args.server_port)),
        protocol=str(args.protocol),
        debug=False,
    )

    # Requests go from client to server, replies the other way.
    client.out = wire1_downstream
    wire1_downstream.out = server
    server.out = wire2_upstream
    wire2_upstream.out = client

    # Serve for 1000 seconds of simulation time, about as long in real time.
    try:
        env.run(until=1000)
    finally:
        client.close()
        server.close()
