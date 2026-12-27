"""A TCP Reno sender and receiver, joined by one switch and four wires.

    sender --> wire1_downstream --> switch port 0 --> wire2_downstream --> receiver
       ^                                                                      |
       +------- wire1_upstream <--- switch port 1 <--- wire2_upstream <-------+

The application writes 512 bytes every 0.1 s (40960 bit/s), more than the
switch port's 16384 bit/s can carry (2048 bytes/s). Every wire adds 0.1 s, so
the first acknowledgment (ACK) is back 0.67 s after the first segment leaves.

The output shows the congestion window `cwnd` growing by one segment for every
ACK (slow start), until the switch's 5-packet buffer overflows from about 2.6 s.
The sender then sends the lost segments again and reduces the window. The sink
reports a throughput of 2048 bytes/s, the rate of the link. All 19968 bytes
that the sender put on the network are acknowledged by 11.6 s. No new data is
sent after 10 s.

    uv run python examples/tcp.py
"""

import simpy

from ns.flow.cc import TCPReno
from ns.flow.flow import Flow
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.port.wire import Wire
from ns.switch.switch import SimplePacketSwitch


def packet_arrival():
    """The application writes data every 0.1 seconds."""
    return 0.1


def packet_size():
    """Each write is 512 bytes, which is also the largest TCP segment here."""
    return 512


def delay_dist():
    """Network wires experience a constant propagation delay of 0.1 seconds."""
    return 0.1


env = simpy.Environment()

# The flow says what to send and when. `finish_time` is in seconds.
flow = Flow(
    fid=0,
    src="flow 1",
    dst="flow 1",
    finish_time=10,
    arrival_dist=packet_arrival,
    size_dist=packet_size,
)

# The endpoints and links. TCPReno decides how much may be unacknowledged.
sender = TCPPacketGenerator(env, flow=flow, cc=TCPReno(), element_id=flow.src, debug=True)

wire1_downstream = Wire(env, delay_dist)
wire1_upstream = Wire(env, delay_dist)
wire2_downstream = Wire(env, delay_dist)
wire2_upstream = Wire(env, delay_dist)

# A switch with two output ports, each a FIFO queue with its own link.
switch = SimplePacketSwitch(
    env,
    nports=2,
    port_rate=16384,  # in bits/second
    buffer_size=5,  # in packets
    debug=True,
)

receiver = TCPSink(env, rec_waits=True, debug=True)

# Wiring of the data path, and of the path that the ACKs take back.
sender.out = wire1_downstream
wire1_downstream.out = switch
wire2_downstream.out = receiver
receiver.out = wire2_upstream
wire2_upstream.out = switch

# The forwarding table (FIB) maps a flow ID to an output port. The data is flow
# 0, and its ACKs are flow 0 + 10000.
fib = {0: 0, 10000: 1}
switch.demux.fib = fib
switch.demux.outs[0].out = wire2_downstream
switch.demux.outs[1].out = wire1_upstream

wire1_upstream.out = sender

# The last ACK arrives long before 100 seconds.
env.run(until=100)
