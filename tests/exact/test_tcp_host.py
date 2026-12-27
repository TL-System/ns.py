"""TCP byte offsets survive host numbering, retransmission and feedback."""

import simpy

from ns.flow.cc import TCPReno
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.utils.recorder import Recorder
from ns.utils.schedule import Origin, seconds, to_ns


def test_hosts_number_attempts_and_acks_from_the_same_flow() -> None:
    env = simpy.Environment()
    a, b = [Host(env, 8e9, origin=Origin(i), process_count=2) for i in (0, 1)]
    recorder = Recorder(env)
    # Reserve uid 0 for the later flow before emitting anything.
    later = Flow(0, "a", "b", size=100, start_time=2)
    TCPPacketGenerator(env, later, TCPReno(), host=a)
    flow = Flow(7, "a", "b", size=200)
    sender = TCPPacketGenerator(env, flow, TCPReno(mss=100, cwnd=200), host=a)
    b.receivers[7] = sink = TCPSink(env, host=b)
    sender.out = recorder.source(a.tx, route=[0], kind="tcp_data")
    sink.out = recorder.source(b.tx, route=[1], kind="tcp_ack")
    data: list[Packet] = []
    acks: list[Packet] = []

    class LoseFirst:
        def put(self, packet: Packet) -> None:
            data.append(packet)
            if len(data) > 1:
                b.put(packet)

    class Feedback:
        def put(self, packet: Packet) -> None:
            acks.append(packet)
            a.put(packet)

    a.out = recorder.departure(LoseFirst(), link=0, source=0, target=1)
    b.out = recorder.departure(Feedback(), link=1, source=1, target=0)
    env.run(until=seconds(1_000_000_500))
    assert sender.last_ack == sink.bytes_delivered == 200
    assert [(p.packet_id, p.uid) for p in data] == [(0, 2), (100, 4), (0, 6)]
    assert [(p.ack, p.uid) for p in acks] == [(0, 1), (200, 3)]
    assert all(p.flow_id == 7 for p in data + acks)
    assert list(recorder.packets) == [2, 4, 1, 6, 3]
    assert a.next_packet_id() == 8


def test_host_origin_orders_simultaneous_starts_and_timeouts() -> None:
    env = simpy.Environment()
    sends: list[tuple[int, int]] = []

    class Lost:
        def put(self, packet: Packet) -> None:
            assert isinstance(packet.flow_id, int)
            sends.append((to_ns(env.now), packet.flow_id))

    for fid in (1, 0):
        host = Host(env, 8e9, origin=Origin(fid), process_count=2)
        sender = TCPPacketGenerator(
            env, Flow(fid, "a", "b", size=1), TCPReno(), host=host
        )
        sender.out = Lost()
    env.run(until=1.1)
    assert sends == [(0, 0), (0, 1), (1_000_000_000, 0), (1_000_000_000, 1)]
