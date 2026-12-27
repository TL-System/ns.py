"""HPCC sees all wire bytes on the link and only bytes still waiting locally."""

import networkx as nx
import pytest
import simpy

from ns.packet.packet import Packet
from ns.scheduler.base import Scheduler
from ns.scheduler.fifo import FIFOServer
from ns.switch.switch import SimplePacketSwitch
from ns.topos.network import Network
from ns.utils.recorder import Tap
from ns.utils.schedule import seconds


@pytest.mark.parametrize("server", ["FIFO", "SP", "DRR", "WRR", "WFQ", "VirtualClock"])
def test_telemetry_stamps_only_data_and_counts_all_traffic(server: str) -> None:
    env = simpy.Environment()
    graph = nx.Graph()
    graph.add_nodes_from([0, 1], type="host")
    graph.add_node("s", type="switch")
    graph.add_edges_from([(0, "s"), (1, "s")])
    graph["s"][1]["rate"] = 8_000_000_000
    net = Network(
        env,
        graph,
        4e9,
        delay=seconds(10),
        server=server,
        weights=[1],
        telemetry=True,
    )
    net.route(0, [0, "s", 1])
    port = net.ports["s", 1]
    assert isinstance(port, Scheduler)
    assert port.out is net.wires["s", 1]
    received: list[Packet] = []
    net.hosts[1].receivers[0] = Tap(received.append)
    packets = [Packet(0, size, i) for i, size in enumerate([32, 100, 64, 50])]
    first, data, ack, tail = packets
    data.kind = tail.kind = "hpcc_data"
    ack.kind = "hpcc_ack"
    ack.hops = ((7, 8, 9, 10),)
    for packet in packets:
        port.put(packet)

    env.run(until=seconds(33))
    assert port.packet_in_service() is data
    link = port.origin.number
    assert data.hops == ((114, 32, 32, 8_000_000_000, link),)
    assert tail.hops == ()
    env.run()
    assert first.hops == ()
    assert ack.hops == ((7, 8, 9, 10),)
    assert tail.hops == ((0, 196, 196, 8_000_000_000, link),)
    assert port.tx_bytes == 246
    assert received == packets


def test_telemetry_between_two_stages_sharing_a_switch_buffer() -> None:
    env = simpy.Environment()
    switch = SimplePacketSwitch(env, 1, 8e9, buffer_size=3, telemetry=True)
    buffer, output = switch.egress_ports[0], switch.ports[0]
    assert isinstance(output, FIFOServer)
    before = FIFOServer(env, 16e9, zero_buffer=True, zero_downstream_buffer=True)
    after = FIFOServer(env, 4e9, zero_buffer=True)
    buffer.out, before.out = before, output
    output.zero_downstream_buffer = True
    output.out = after
    received: list[Packet] = []
    after.out = Tap(received.append)
    packets = [Packet(0, size, i) for i, size in enumerate([100, 120, 60])]
    for packet in packets:
        packet.kind = "hpcc_data"
        buffer.put(packet)

    env.run(until=seconds(331))
    assert output.total_packets() == 0
    assert buffer.packet_count == 3 and buffer.byte_size == 280
    assert buffer.put(Packet(env.now, 80, 3)) is None
    # Only the third packet is waiting when the second starts service.
    assert [p.hops[0][:3] for p in packets] == [
        (0, 50, 0),
        (60, 150, 100),
        (0, 270, 220),
    ]
    env.run(until=seconds(351))
    assert buffer.packet_count == 2 and buffer.byte_size == 180
    env.run()
    assert output.tx_bytes == 280
    assert received == packets
    assert buffer.packet_count == buffer.byte_size == 0
    assert not before.stores[0].items and not output.stores[0].items
