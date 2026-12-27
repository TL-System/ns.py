"""A plain env.run() ends with the last acknowledgment, not with an idle timer."""

import simpy

from ns.flow.cc import TCPReno
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.port.wire import Wire


def connected_hosts(env):
    """Join two 8 Gbit/s hosts by a wire of 1 µs in each direction."""
    left, right = Host(env, 8e9), Host(env, 8e9)
    for source, target in ((left, right), (right, left)):
        source.out = Wire(env, lambda: 1e-6)
        source.out.out = target
    return left, right


def last_ack_time(env, sender):
    """Run until nothing is left to do, and return when the last ACK arrived."""
    arrivals = []
    accept = sender.put

    def put(packet):
        arrivals.append(env.now)
        accept(packet)

    sender.put = put
    env.run()
    return arrivals[-1]


def test_a_roce_run_ends_with_the_last_ack():
    env = simpy.Environment()
    left, right = connected_hosts(env)
    sink = RoCESink(env, host=right, size=5000)
    flow = Flow(0, 0, 1, size=5000)
    sender = RoCEPacketGenerator(env, flow, host=left, mtu=1000, rto=1e-3, window=1000, sink=sink)

    assert last_ack_time(env, sender) == env.now
    assert sender.snd_una == 5000 and sender.timeouts == 0


def test_a_tcp_run_ends_with_the_last_ack():
    env = simpy.Environment()
    left, right = connected_hosts(env)
    sender = TCPPacketGenerator(env, Flow(0, 0, 1, size=5000), TCPReno(mss=1000), host=left)
    right.receivers[0] = TCPSink(env, host=right)

    assert last_ack_time(env, sender) == env.now
    assert sender.last_ack == 5000
