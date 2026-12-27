"""Elements that hold or forward packets tell the sender whether one was accepted."""

import pytest
import simpy

from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.port.port import Port
from ns.utils.delayer import Delayer, StackDelayer
from ns.utils.misc import TrTCM
from ns.utils.recorder import Recorder
from ns.utils.splitter import NWaySplitter, Splitter


def build(env, kind, out):
    """Connect an element to `out`, and a splitter's other branches to sinks."""
    if kind == "splitter":
        element = Splitter()
        element.out1, element.out2 = out, PacketSink(env)
    elif kind == "n-way":
        element = NWaySplitter(3)
        element.outs = [out, PacketSink(env), PacketSink(env)]
    else:
        element = {
            "delayer": lambda: Delayer(env, 0),
            "stack": lambda: StackDelayer(env, float("inf")),
            "marker": lambda: TrTCM(env, pir=8000, pbs=1000, cir=8000, cbs=1000),
        }[kind]()
        element.out = out
    return element


@pytest.mark.parametrize("kind", ["delayer", "stack", "marker", "splitter", "n-way"])
def test_an_accepted_packet_can_be_yielded_and_is_recorded_as_admitted(kind):
    env = simpy.Environment()
    element = build(env, kind, PacketSink(env))
    recorder = Recorder(env)
    tap = recorder.arrival(element, link=0, node=1)

    def send():
        yield tap.put(Packet(0, 100, 0, flow_id=0))
        return env.now

    assert env.run(env.process(send())) == 0
    assert [row[2] for row in recorder.arrivals] == ["admitted"]


@pytest.mark.parametrize("kind", ["marker", "splitter", "n-way"])
def test_a_drop_behind_a_forwarding_element_is_reported(kind):
    env = simpy.Environment()
    full = Port(env, rate=8, qlimit=0)
    full.out = PacketSink(env)

    assert build(env, kind, full).put(Packet(0, 100, 0)) is None


@pytest.mark.parametrize("kind", ["splitter", "n-way"])
def test_an_unconnected_first_branch_reports_no_acceptance(kind):
    env = simpy.Environment()

    assert build(env, kind, None).put(Packet(0, 100, 0)) is None
