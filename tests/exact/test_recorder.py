"""Check CSV bytes and transparency at a source, a queue and a sink."""

from pathlib import Path

import pytest
import simpy

from ns.demux.fib_demux import FIBDemux
from ns.demux.flow_demux import FlowDemux
from ns.demux.random_demux import RandomDemux
from ns.host.host import Host
from ns.packet.constant import ConstantSource
from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.packet.tcp_sink import TCPSink
from ns.port.port import Port
from ns.utils.recorder import Recorder
from ns.utils.schedule import processed, seconds


@pytest.mark.parametrize("kind", ["fib", "flow", "random"])
def test_tap_sees_sink_admission_through_demux(kind: str) -> None:
    env = simpy.Environment()
    recorder = Recorder(env)
    sink = PacketSink(env)
    if kind == "fib":
        demux = FIBDemux(ends={0: sink})
    elif kind == "flow":
        demux = FlowDemux([sink])
    else:
        demux = RandomDemux(env, [1])
        demux.outs[0] = sink
    tap = recorder.arrival(demux, link=2, node=3)
    first = tap.put(Packet(0, 10, 0))
    second = tap.put(Packet(0, 10, 1))
    assert sink.packets_received[0] == 2
    assert recorder.arrivals == [(0, 0, "admitted", 3, 2), (1, 0, "admitted", 3, 2)]
    assert first is second and first.processed


def test_tap_sees_a_full_port_and_a_missing_route_through_demux() -> None:
    env = simpy.Environment()
    recorder = Recorder(env)
    port = Port(env, rate=8e9, qlimit=1)
    port.out = sink = PacketSink(env)
    demux = FIBDemux({0: 0}, [port])
    tap = recorder.arrival(demux, link=2, node=3)
    accepted = tap.put(Packet(0, 10, 0))
    assert tap.put(Packet(0, 10, 1)) is None
    assert tap.put(Packet(0, 10, 2, flow_id=1)) is None
    env.run()
    assert sink.packets_received[0] == 1
    assert port.packets_dropped == demux.packets_dropped == 1
    assert recorder.arrivals == [
        (0, 0, "admitted", 3, 2),
        (1, 0, "dropped", 3, 2),
        (2, 0, "dropped", 3, 2),
    ]
    assert accepted.processed


def test_tcp_sink_accepts_data_even_if_the_ack_is_dropped() -> None:
    env = simpy.Environment()
    sink = TCPSink(env)
    sink.out = replies = FIBDemux()
    first = sink.put(Packet(0, 10, 0))
    second = sink.put(Packet(0, 10, 10))
    assert replies.packets_dropped == 2
    assert sink.bytes_delivered == 20
    assert first is second and first.processed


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
        b"payload,time_ns,disposition,node,link\n4,9,admitted,5,7\n3,9,dropped,5,6\n"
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
    assert (tmp_path / "arrivals.csv").read_bytes() == (b"payload,time_ns,disposition,node,link\n")
    assert (tmp_path / "departures.csv").read_bytes() == (b"payload,time_ns,link,source,target\n")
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

    class Receiver:
        def put(self, packet: Packet) -> None:
            echo = Packet(env.now, 40, 1, flow_id=packet.flow_id)
            echo.ece = True
            ack.put(echo)

    delivered = recorder.arrival(Receiver(), link=8, node=2, disposition="delivered")
    delivered.put(Packet(0, 16.0, 0))
    recorder.write(tmp_path)
    assert sink.bytes_received[0] == 40
    assert (tmp_path / "arrivals.csv").read_text().splitlines()[1:] == [
        "0,0,delivered,2,8",
        "1,0,feedback,1,9",
    ]
    assert (tmp_path / "packets.csv").read_text().splitlines()[1:] == [
        "0,0,data,16,8,1,0",
        "1,0,tcp_ack,40,9,1,1",
    ]


def test_reusing_a_source_id_cannot_merge_two_transmissions() -> None:
    env = simpy.Environment()
    source = Recorder(env).source(PacketSink(env), route=[0])
    source.put(Packet(0, 64, 0))
    with pytest.raises(ValueError, match="Packet ID 0.*Host"):
        source.put(Packet(1, 64, 0))


def test_roce_echo_is_separate_from_the_feedback_packets_own_mark(
    tmp_path: Path,
) -> None:
    env = simpy.Environment()
    recorder = Recorder(env)
    source = recorder.source(PacketSink(env), route=[1])
    for uid, kind in enumerate(("roce_ack", "roce_nack")):
        reply = Packet(0, 64, uid)
        reply.kind = kind
        reply.ack = 100
        reply.ece = True
        source.put(reply)
    recorder.write(tmp_path)
    assert (tmp_path / "packets.csv").read_text().splitlines()[1:] == [
        "0,0,roce_ack,64,1,0,0",
        "1,0,roce_nack,64,1,0,0",
    ]


def test_two_distributions_can_share_local_packet_numbers(tmp_path: Path) -> None:
    env = simpy.Environment()
    host = Host(env, rate=8e9)
    recorder = Recorder(env)
    for fid in (1, 0):
        source = DistPacketGenerator(
            env,
            "src",
            lambda: 1,
            lambda: 10,
            size=20,
            flow_id=fid,
        )
        source.out = recorder.source(host.tx, route=[4])
    sink = PacketSink(env)
    arrival = recorder.arrival(sink, link=4, node=1, disposition="delivered")
    host.out = recorder.departure(arrival, link=4, source=0, target=1)
    env.run()
    recorder.write(tmp_path)
    assert [row[0] for row in recorder.departures] == [1, 0, 3, 2]
    assert [row[0] for row in recorder.arrivals] == [1, 0, 3, 2]
    assert (tmp_path / "packets.csv").read_text().splitlines()[1:] == [
        "0,1,data,10,4,1,0",
        "1,0,data,10,4,1,0",
        "2,1,data,10,4,1,0",
        "3,0,data,10,4,1,0",
    ]


def test_shared_id_explains_how_to_number_several_flows() -> None:
    env = simpy.Environment()
    tap = Recorder(env).arrival(PacketSink(env), link=0, node=1)
    tap.put(Packet(0, 64, 0, flow_id=0))
    with pytest.raises(ValueError, match="Packet ID 0.*Host.*DistPacketGenerator.*TCP"):
        tap.put(Packet(1, 64, 0, flow_id=1))


def test_recording_example_in_docs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path(__file__).resolve().parents[2]
    doc = root / "docs/content/docs/building/monitors.mdx"
    code = doc.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    monkeypatch.chdir(tmp_path)
    exec(code, {})

    trace = tmp_path / "build/trace"
    assert (trace / "departures.csv").read_text().splitlines()[1:] == [
        "0,200,0,0,1",
        "1,300,0,0,1",
        "2,1200,0,0,1",
        "3,1300,0,0,1",
    ]
    assert (trace / "arrivals.csv").read_text().splitlines()[1:] == [
        "0,300,delivered,1,0",
        "1,400,delivered,1,0",
        "2,1300,delivered,1,0",
        "3,1400,delivered,1,0",
    ]
    assert (trace / "packets.csv").read_text().splitlines()[1:] == [
        "0,0,data,100,0,1,0",
        "1,1,data,100,0,1,0",
        "2,0,data,100,0,1,0",
        "3,1,data,100,0,1,0",
    ]
