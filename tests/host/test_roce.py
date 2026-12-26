"""What a shared card puts on the link, including simultaneous requests."""

import simpy

from ns.host.host import Host
from ns.packet.packet import Packet
from ns.utils.schedule import TIMER, call_at, to_ns


class Link:
    def __init__(self, env: simpy.Environment) -> None:
        self.env = env
        self.rows: list[tuple[int, int, int]] = []

    def put(self, packet: Packet) -> None:
        assert isinstance(packet.flow_id, int)
        self.rows.append((to_ns(self.env.now), packet.flow_id, packet.packet_id))


def test_feedback_goes_first_in_time_flow_and_transmission_order() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    host.out = link = Link(env)
    host.tx.put(Packet(0, 100, 0, flow_id=0))
    tcp = Packet(0, 40, 1, flow_id=0)
    tcp.ack = 100
    host.tx.put(tcp)

    # The first packet is already in service. TCP ACKs share the data queue.
    for when, fid, psn, kind in [
        (20, 3, 1, "roce_ack"),
        (20, 2, 2, "roce_nack"),
        (20, 2, 0, "roce_ack"),
        (100, 1, 3, "roce_ack"),
    ]:
        reply = Packet(0, 10, psn, flow_id=fid)
        reply.kind = kind
        reply.ack = psn
        call_at(env, when, host.tx.put, reply, TIMER)
    env.run()
    assert link.rows == [
        (100, 0, 0), (110, 2, 2), (120, 2, 0), (130, 3, 1),
        (140, 1, 3), (180, 0, 1),
    ]


def test_paused_feedback_keeps_its_place_on_resume() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    host.out = link = Link(env)
    host.pause(3)
    for fid in (1, 2, 3):
        packet = Packet(0, 10, 0, flow_id=fid)
        if fid == 3:
            packet.kind = "roce_nack"
            packet.ack = 0
        host.tx.put(packet)
    call_at(env, 10, host.resume, 3)
    env.run()
    assert link.rows == [(10, 1, 0), (20, 3, 0), (30, 2, 0)]
