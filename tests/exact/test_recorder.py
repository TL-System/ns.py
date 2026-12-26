"""Check CSV bytes and transparency at a source, a queue and a sink."""

from pathlib import Path

import pytest
import simpy

from ns.host.host import Host
from ns.packet.constant import ConstantSource
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.utils.recorder import Recorder
from ns.utils.schedule import processed, seconds


def test_tied_departures_sort_by_sender_and_arrivals_keep_run_order(
    tmp_path: Path,
) -> None:
    env = simpy.Environment(initial_time=seconds(9))
    recorder = Recorder(env)
    accepted = processed(env)

    class Queue:
        def put(self, packet: Packet) -> simpy.Event | None:
            return accepted if packet.size == 10 else None

    queue = Queue()
    for payload, sender, link, size in [(4, 2, 7, 10), (3, 1, 6, 20)]:
        arrival = recorder.arrival(queue, link=link, node=5)
        departure = recorder.departure(arrival, link=link, source=sender, target=5)
        tap = recorder.source(departure, route=[link, 8])
        packet = Packet(0, size, payload, flow_id=sender)
        assert tap.put(packet) is (accepted if size == 10 else None)
    recorder.write(tmp_path)
    assert (tmp_path / "departures.csv").read_bytes() == (
        b"payload,time_ns,link,source,target\n3,9,6,1,5\n4,9,7,2,5\n"
    )
    assert (tmp_path / "arrivals.csv").read_bytes() == (
        b"payload,time_ns,disposition,node,link\n"
        b"4,9,admitted,5,7\n3,9,dropped,5,6\n"
    )
    assert (tmp_path / "packets.csv").read_bytes() == (
        b"payload,flow,kind,size_bytes,route,hop,ecn_marked\n"
        b"3,1,data,20,6;8,1,0\n4,2,data,10,7;8,1,0\n"
    )


def test_cutoff_keeps_queued_packets_and_excludes_pending_departures(
    tmp_path: Path,
) -> None:
    env = simpy.Environment()
    host = Host(env, rate=8e9)
    source = ConstantSource(host, 10, seconds(1), size=30)
    recorder = Recorder(env)
    source.out = recorder.source(host.tx, route=[3])
    host.out = recorder.departure(PacketSink(env), link=3, source=0, target=1)
    env.run(until=seconds(10))
    recorder.write(tmp_path)
    assert (tmp_path / "arrivals.csv").read_bytes() == (
        b"payload,time_ns,disposition,node,link\n"
    )
    assert (tmp_path / "departures.csv").read_bytes() == (
        b"payload,time_ns,link,source,target\n"
    )
    assert (tmp_path / "packets.csv").read_bytes() == (
        b"payload,flow,kind,size_bytes,route,hop,ecn_marked\n"
        b"0,0,data,10,3,0,0\n1,0,data,10,3,0,0\n2,0,data,10,3,0,0\n"
    )


def test_delivery_and_immediate_feedback_preserve_arrival_order(tmp_path: Path) -> None:
    env = simpy.Environment()
    recorder = Recorder(env)
    sink = PacketSink(env)
    feedback = recorder.arrival(sink, link=9, node=1, disposition="feedback")
    ack = recorder.source(feedback, route=[9], kind="tcp_ack")

    class Echo(Packet):
        ece = True

    class Receiver:
        def put(self, packet: Packet) -> None:
            ack.put(Echo(env.now, 40, 1, flow_id=packet.flow_id))

    delivered = recorder.arrival(Receiver(), link=8, node=2, disposition="delivered")
    delivered.put(Packet(0, 16.0, 0))
    recorder.write(tmp_path)
    assert sink.bytes_received[0] == 40
    assert (tmp_path / "arrivals.csv").read_text().splitlines()[1:] == [
        "0,0,delivered,2,8", "1,0,feedback,1,9"
    ]
    assert (tmp_path / "packets.csv").read_text().splitlines()[1:] == [
        "0,0,data,16,8,1,0", "1,0,tcp_ack,40,9,1,1"
    ]


def test_reusing_a_source_id_cannot_merge_two_transmissions() -> None:
    env = simpy.Environment()
    source = Recorder(env).source(PacketSink(env), route=[0])
    source.put(Packet(0, 64, 0))
    with pytest.raises(ValueError, match="Packet ID"):
        source.put(Packet(1, 64, 0))
