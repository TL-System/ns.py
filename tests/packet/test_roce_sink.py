"""Go-back-N discards gaps and reports only the in-order byte frontier."""

import pytest
import simpy

from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.roce_sink import RoCESink
from ns.utils.schedule import call_at, seconds, to_ns


class Replies:
    def __init__(self, env: simpy.Environment) -> None:
        self.env = env
        self.packets: list[Packet] = []
        self.departures: list[int] = []

    def put(self, packet: Packet) -> None:
        self.packets.append(packet)
        self.departures.append(to_ns(self.env.now))


def data(psn: int, size: int = 100, marked: bool = False) -> Packet:
    packet = Packet(0, size, psn, src="a", dst="b", flow_id=4)
    packet.kind = "roce_data"
    packet.ect = True
    packet.ce = marked
    packet.sent_time = seconds(10)
    return packet


def test_only_in_order_bytes_count_and_the_last_short_frame_gets_an_ack() -> None:
    env = simpy.Environment(initial_time=seconds(20))
    host = Host(env, 8e9)
    host.out = link = Replies(env)
    sink = RoCESink(env, host=host, size=350, ack_every_packets=2, ack_size=20)
    accepted = sink.put(data(100, marked=True))  # discarded
    sink.put(data(0, marked=True))
    assert sink.bytes_delivered == 100
    sink.put(data(100))
    sink.put(data(200))
    assert sink.put(data(300, 50, marked=True)) is accepted
    env.run()
    assert sink.bytes_delivered == 350
    assert sink.bytes_received[4] == 450
    assert link.departures == [40, 60, 80]
    assert [(p.kind, p.ack, p.ece) for p in link.packets] == [
        ("roce_nack", 0, True),
        ("roce_ack", 200, False),
        ("roce_ack", 350, True),
    ]
    for uid, reply in enumerate(link.packets):
        assert (reply.uid, reply.flow_id, reply.src, reply.dst) == (uid, 4, "b", "a")
        assert reply.sent_time == seconds(10)
        assert not reply.ect and not reply.ce


def test_default_nack_interval_is_inclusive_and_per_missing_byte() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    host.out = link = Replies(env)
    sink = RoCESink(env, host=host, size=500, ack_every_packets=2)
    for when, psn in [
        (0, 100),
        (499_999, 200),
        (500_000, 300),
        (500_001, 0),
        (500_002, 200),
        (500_003, 100),
        (500_004, 200),
    ]:
        call_at(env, when, sink.put, data(psn))
    env.run()
    # The third NACK starts a new two-packet group.
    assert link.departures == [64, 500_064, 500_128, 500_192]
    assert [(p.kind, p.ack) for p in link.packets] == [
        ("roce_nack", 0),
        ("roce_nack", 0),
        ("roce_nack", 100),
        ("roce_ack", 300),
    ]
    assert sink.bytes_delivered == 300
    assert host.next_packet_id() == 4


@pytest.mark.parametrize("duplicate_ack", [False, True])
def test_a_duplicate_resets_the_cadence_only_if_answered(duplicate_ack: bool) -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    host.out = link = Replies(env)
    sink = RoCESink(
        env,
        host=host,
        size=400,
        ack_every_packets=2,
        duplicate_ack=duplicate_ack,
    )
    for psn in (0, 0, 100, 200, 300, 300):
        sink.put(data(psn))
    env.run()
    expected = [100, 300, 400, 400] if duplicate_ack else [200, 400]
    assert [p.ack for p in link.packets] == expected
    assert sink.bytes_delivered == 400
    assert sink.packets_received[4] == 6


def test_invalid_receiver_settings_and_packets() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    with pytest.raises(ValueError, match="size"):
        RoCESink(env, host=host, size=0)
    with pytest.raises(ValueError, match="ack_every_packets"):
        RoCESink(env, host=host, size=500, ack_every_packets=0)
    with pytest.raises(ValueError, match="ack_size"):
        RoCESink(env, host=host, size=500, ack_size=0)
    with pytest.raises(ValueError, match="nack_interval"):
        RoCESink(env, host=host, size=500, nack_interval=-1)
    sink = RoCESink(env, host=host, size=500)
    with pytest.raises(ValueError, match="size"):
        sink.put(data(400, 101))
