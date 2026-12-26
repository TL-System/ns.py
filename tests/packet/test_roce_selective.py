"""Selective RoCE as seen at the two ends of the link."""

import pytest
import simpy

from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.roce_selective import SelectiveAck, SelectiveRoCESink
from ns.utils.recorder import Tap


def data(psn: int, size: int = 100, *, marked: bool = False) -> Packet:
    packet = Packet(0, size, psn, src="a", dst="b", flow_id=4)
    packet.kind = "roce_data"
    packet.ce = marked
    return packet


def test_gap_closure_duplicates_and_both_window_edges() -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    sink = SelectiveRoCESink(env, host=host, size=450, mtu=100, reorder_packets=3)
    replies: list[SelectiveAck] = []
    host.out = Tap(replies.append)
    sink.put(data(300))  # At the upper edge. No ACK and no buffering.
    sink.put(data(200, marked=True))
    sink.put(data(200))
    sink.put(data(0))
    assert sink.bytes_delivered == 100
    sink.put(data(100))
    assert sink.bytes_delivered == 300
    sink.put(data(400, 50))
    sink.put(data(300))
    sink.put(data(100))  # Four packets behind the short final frame's ACK.
    sink.put(data(200))  # Exactly three packets behind it.
    env.run()
    assert sink.packets_received[4] == 9
    assert sink.bytes_delivered == 450
    assert [(p.packet_id, p.ack, p.sack) for p in replies] == [
        (200, 0, {200}), (200, 0, {200}), (0, 100, {200}),
        (100, 300, set()), (400, 300, {400}), (300, 450, set()),
        (200, 450, set()),
    ]
    assert replies[0].ece and not replies[1].ece
    assert all(p.is_roce_control and not p.ce and not p.ect for p in replies)
    assert all((p.src, p.dst, p.flow_id, p.size) == ("b", "a", 4, 64) for p in replies)


def test_each_report_keeps_its_own_trigger_relative_64_packet_slice() -> None:
    env = simpy.Environment()
    sink = SelectiveRoCESink(
        env, host=Host(env, 8e9), size=9000, mtu=100, reorder_packets=90,
    )
    replies: list[SelectiveAck] = []
    sink.out = Tap(replies.append)
    for psn in (100, 200, 6400, 6500, 6600, 0):
        sink.put(data(psn))
    assert [p.sack for p in replies] == [
        {100}, {100, 200}, {100, 200, 6400}, {200, 6400, 6500},
        {6400, 6500, 6600}, {6400, 6500, 6600},
    ]
    assert replies[-1].ack == 300


@pytest.mark.parametrize(("psn", "size"), [(-100, 100), (1, 100), (0, 99), (200, 51)])
def test_receiver_requires_aligned_whole_frames(psn: int, size: int) -> None:
    env = simpy.Environment()
    sink = SelectiveRoCESink(env, host=Host(env, 8e9), size=250, mtu=100)
    with pytest.raises(ValueError, match="frame"):
        sink.put(data(psn, size))
    assert sink.bytes_delivered == 0


@pytest.mark.parametrize(
    ("size", "mtu", "reorder", "ack", "name"),
    [
        (0, 100, 1, 32, "size"), (100, 0, 1, 32, "mtu"),
        (100, 100, 0, 32, "reorder_packets"), (100, 100, 32641, 32, "reorder_packets"),
        (100, 100, 1, 31, "ack_size"),
    ],
)
def test_invalid_receiver_settings(
    size: int, mtu: int, reorder: int, ack: int, name: str,
) -> None:
    env = simpy.Environment()
    with pytest.raises(ValueError, match=name):
        SelectiveRoCESink(
            env, host=Host(env, 8e9), size=size, mtu=mtu,
            reorder_packets=reorder, ack_size=ack,
        )
