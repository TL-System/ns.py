"""Which entropy values return to a sender, and when it can use them again."""

import pytest
import simpy

from ns.host.host import Host
from ns.packet.dcqcn_source import DCQCNSink
from ns.packet.packet import Packet
from ns.packet.roce_sink import SelectiveRoCESink
from ns.packet.tcp_sink import TCPSink
from ns.utils.recorder import Tap


@pytest.mark.parametrize("transport", ["tcp", "selective"])
def test_reply_echoes_the_triggering_value_even_on_a_duplicate(transport: str) -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    if transport == "tcp":
        sink = TCPSink(env, host=host)
    else:
        sink = SelectiveRoCESink(env, host=host, size=1000, mtu=1000)
    replies: list[Packet] = []
    sink.out = Tap(replies.append)

    # Two attempts at the same byte offset and on the same path can have
    # different entropy values. The second arrival carries the mark.
    for value in (2, 0):
        packet = Packet(0, 1000, 0)
        packet.spray_index = 1
        packet.spray_value = value
        packet.ect = True
        packet.ce = value == 0
        sink.put(packet)

    assert [reply.spray_value for reply in replies] == [2, 0]
    assert [reply.ece for reply in replies] == [False, True]
    assert [reply.spray_index for reply in replies] == [None, None]


def test_cnp_echoes_only_the_mark_that_earned_a_notification() -> None:
    env = simpy.Environment()
    sink = DCQCNSink(env, host=Host(env, 8e9), cnp_interval=1e-6)
    replies: list[Packet] = []
    sink.out = Tap(replies.append)

    # A second mark in the same microsecond earns no CNP. The next one,
    # exactly at the deadline, carries its own value.
    for value in (3, 2, 1):
        if value == 1:
            env.run(until=1e-6)
        packet = Packet(env.now, 1000, value)
        packet.ce = True
        packet.spray_value = value
        sink.put(packet)

    assert [reply.spray_value for reply in replies] == [3, 1]
