"""Unreliable DCQCN data and congestion notification packets on a shared card."""

from collections.abc import Generator

import pytest
import simpy

from ns.demux.fib_demux import FIBDemux
from ns.flow.dcqcn import DCQCN
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.dcqcn_source import DCQCNSink, DCQCNSource
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer
from ns.utils.recorder import Tap
from ns.utils.schedule import call_at, seconds, to_ns


def test_cnp_precedes_queued_data_and_cannot_be_marked() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    host.out = queue = FIFOServer(env, 8e9, ecn=ECNRamp(1, 1, 1, 1024))
    queue.out = sink = PacketSink(env)
    data = Packet(0, 100, 0, flow_id=0)
    cnp = Packet(0, 64, 1, flow_id=1)
    cnp.kind = "dcqcn_cnp"
    host.tx.put(data)
    host.tx.put(cnp)
    env.run()
    assert sink.arrivals[1] == [seconds(128)]
    assert sink.arrivals[0] == [seconds(264)]
    assert data.ce and not cnp.ce


def test_default_pacing_fills_an_empty_100_gbit_link() -> None:
    env = simpy.Environment()
    a, b = Host(env, 100e9), Host(env, 100e9)
    a.out, b.out = b, a
    sink = DCQCNSink(env, host=b)
    flow = Flow(0, "a", "b", size=100_000)
    DCQCNSource(env, flow, DCQCN(100e9), host=a, mtu=1000, sink=sink)
    env.run()
    # 100 packets of 8000 bits each take 80 ns apiece at 100 Gbit/s.
    assert sink.bytes_received[0] == 100_000
    assert to_ns(sink.last_arrival[0]) == 8000


@pytest.mark.parametrize(
    ("interval", "expected"), [(None, [81, 243, 405]), (1e-6, [0, 1000, 2000])]
)
def test_pacing_uses_the_maximum_rate_unless_overridden(
    interval: float | None,
    expected: list[int],
) -> None:
    env = simpy.Environment()
    host = Host(env, 200e9)
    cc = DCQCN(100e9, rate=50e9)
    # 8008 bits take 80.08 ns at the maximum rate, rounded up to 81 ns.
    # Two such ticks at the initial rate buy one packet.
    source = DCQCNSource(
        env,
        Flow(0, 0, 1, size=3003),
        cc,
        host=host,
        mtu=1001,
        pacing_interval=interval,
    )
    source.out = sink = PacketSink(env)
    env.run()
    assert [to_ns(t) for t in sink.packet_times[0]] == expected


def test_fractional_credit_is_carried_and_each_tick_sends_at_most_one_packet() -> None:
    env = simpy.Environment()
    a, b = Host(env, 8e9), Host(env, 8e9)
    a.out, b.out = b, a
    sink = DCQCNSink(env, host=b)
    flow = Flow(0, "a", "b", size=225, start_time=seconds(10))
    source = DCQCNSource(
        env,
        flow,
        DCQCN(3e9),
        host=a,
        mtu=100,
        pacing_interval=seconds(100),
        sink=sink,
    )
    # 37.5 bytes per tick, including the first. The last 25 bytes fit in
    # the remainder of tick six but must wait for tick seven.
    env.run(until=source.action)
    assert to_ns(env.now) == 610
    assert source.packets_sent == 3
    assert source.bytes_emitted == 225
    assert sink.bytes_received[0] == 200
    env.run()
    assert [to_ns(t) for t in sink.packet_times[0]] == [210, 510, 610]
    assert sink.packet_sizes[0] == [100, 100, 25]
    assert sink.cnps_sent == source.cnps_received == 0
    assert a.next_packet_id() == 3


def test_cnp_interval_is_per_flow_inclusive_and_counts_only_marked_arrivals() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    receiver = DCQCNSink(env, host=host, cnp_interval=seconds(100))
    replies: list[Packet] = []
    host.out = Tap(replies.append)
    for uid, (time, fid, ce) in enumerate(
        [
            (0, 1, False),
            (1, 1, True),
            (1, 2, True),
            (100, 1, True),
            (101, 1, True),
            (201, 1, False),
        ]
    ):
        packet = Packet(seconds(time), 100, uid, src="a", dst="b", flow_id=fid)
        packet.ce = ce
        call_at(env, time, receiver.put, packet)
    env.run()
    assert receiver.bytes_received == {1: 500, 2: 100}
    assert receiver.cnps_sent == 3
    assert [(to_ns(p.time), p.flow_id, p.packet_id, p.uid) for p in replies] == [
        (1, 1, 1, 0),
        (1, 2, 2, 1),
        (101, 1, 4, 2),
    ]
    for p in replies:
        assert (p.kind, p.size, p.src, p.dst) == ("dcqcn_cnp", 64, "b", "a")
        assert not p.ect and not p.ce and p.ack is None


def test_cnp_before_a_tied_tick_and_after_the_final_packet() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    host.out = sink = PacketSink(env)
    cc = DCQCN(
        8e9,
        g=1,
        alpha_resume_interval_ns=100,
        rate_decrease_interval_ns=99,
        rp_timer_ns=200,
    )
    source = DCQCNSource(
        env,
        Flow(0, "a", "b", size=300),
        cc,
        host=host,
        mtu=100,
        pacing_interval=seconds(100),
    )
    for when in (100, 200, 900):
        cnp = Packet(seconds(when), 64, 0)
        cnp.kind = "dcqcn_cnp"
        call_at(env, when, host.put, cnp)
    env.run()
    assert [to_ns(t) for t in sink.packet_times[0]] == [0, 100, 300]
    assert source.cnps_received == 3
    assert cc.rate == 4_000_000_000
    assert cc.alpha == 0  # Settled through the last tick, frozen thereafter.


def test_stopped_source_reserves_only_tokens_with_a_tick_and_freezes() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    host.out = sink = PacketSink(env)
    cc = DCQCN(8e9, g=0, rate_decrease_interval_ns=49)
    source = DCQCNSource(
        env,
        Flow(0, 0, 1, size=300, finish_time=seconds(201)),
        cc,
        host=host,
        mtu=100,
        pacing_interval=seconds(100),
    )
    for when in (150, 250):
        cnp = Packet(seconds(when), 64, 0)
        cnp.kind = "dcqcn_cnp"
        call_at(env, when, source.put, cnp)
    env.run(until=source.action)
    assert to_ns(env.now) == 200
    env.run()
    assert source.bytes_emitted == sink.bytes_received[0] == 200
    assert cc.rate == 4_000_000_000
    assert source.cnps_received == 2
    assert host.next_packet_id() == 3  # The third token never left.


def test_empty_ticks_on_a_shared_host_preserve_token_order() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    packets: list[Packet] = []
    host.out = Tap(packets.append)
    for fid, interval in enumerate((100, 300)):
        DCQCNSource(
            env,
            Flow(fid, 0, 1, size=400),
            DCQCN(4e9),
            host=host,
            mtu=200,
            pacing_interval=seconds(interval),
        )
    env.run()
    # Both queues earn their first packet at 300 ns. Flow 1 set that
    # tick first and reserves its next ID first, but flow 0 leaves first.
    assert [(to_ns(p.time), p.flow_id, p.uid) for p in packets] == [
        (300, 0, 0),
        (300, 1, 1),
        (600, 1, 2),
        (700, 0, 3),
    ]
    assert all(p.ect and p.kind == "data" for p in packets)


def incast_send_times(monitored: bool) -> list[list[float]]:
    env = simpy.Environment()
    hosts = {i: Host(env, 8e9) for i in range(2)}
    destination = Host(env, 8e9)
    destination.out = FIBDemux(ends=hosts)
    port = FIFOServer(env, 8e9, ecn=ECNRamp(1000, 1000, 1, 32_000))
    port.out = destination
    sink = DCQCNSink(env, host=destination)
    sources = []
    for fid, host in hosts.items():
        host.out = port
        flow = Flow(fid, fid, "dst", size=16_000)
        source = DCQCNSource(env, flow, DCQCN(8e9), host=host, mtu=1000, sink=sink)
        sources.append(source)

    samples: list[int] = []

    def monitor() -> Generator[simpy.Event, None, None]:
        """Read each active sender's rate every 10 µs."""
        while any(not s.action.triggered for s in sources):
            yield env.timeout(10e-6)
            for sender in sources:
                if not sender.action.triggered:
                    cc = sender.congestion_control
                    cc.advance(to_ns(env.now))
                    samples.append(cc.rate)

    if monitored:
        env.process(monitor())
    env.run()
    assert sink.packets_received == {0: 16, 1: 16}
    if monitored:
        assert min(samples) < 8e9
    return [sink.packet_times[fid] for fid in hosts]


def test_monitoring_rates_preserves_incast_send_times() -> None:
    assert incast_send_times(monitored=True) == incast_send_times(monitored=False)


def test_missing_receiver_identifies_the_flow_and_how_to_connect_it() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    host.out = Host(env, 8e9)
    flow = Flow(7, "a", "b", size=1000)
    DCQCNSource(env, flow, DCQCN(8e9), host=host, mtu=1000)
    with pytest.raises(ValueError, match="receiver.*flow 7.*sink="):
        env.run()


def test_invalid_controller_cannot_stall_pacing() -> None:
    with pytest.raises(ValueError, match="rate"):
        DCQCN(8e9, rate=9e9)
    with pytest.raises(ValueError, match="rate"):
        DCQCN(8e9, min_rate=0)
    with pytest.raises(ValueError, match="rate"):
        DCQCN(8e9 + 0.5)
    with pytest.raises(ValueError, match="interval.*integer"):
        DCQCN(8e9, rp_timer_ns=0)
    with pytest.raises(ValueError, match="interval"):
        DCQCN(8e9, alpha_resume_interval_ns=-1)
    with pytest.raises(ValueError, match="interval"):
        DCQCN(8e9, rate_decrease_interval_ns=0)
    with pytest.raises(ValueError, match="gain"):
        DCQCN(8e9, g=1.2)


def test_invalid_source_and_receiver_settings() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    cc = DCQCN(8e9)
    flow = Flow(0, 0, 1, size=10)
    with pytest.raises(ValueError, match="cnp_interval"):
        DCQCNSink(env, host=host, cnp_interval=-1)
    with pytest.raises(ValueError, match="size"):
        DCQCNSource(env, Flow(0, 0, 1), cc, host=host, mtu=100)
    with pytest.raises(ValueError, match="mtu"):
        DCQCNSource(env, flow, cc, host=host, mtu=0)
    with pytest.raises(ValueError, match="pacing_interval"):
        DCQCNSource(env, flow, cc, host=host, mtu=100, pacing_interval=0.1e-9)
    with pytest.raises(ValueError, match="start_time"):
        early = Flow(0, 0, 1, size=1, start_time=-1)
        DCQCNSource(env, early, cc, host=host, mtu=100)
    assert host.next_packet_id() == 0
