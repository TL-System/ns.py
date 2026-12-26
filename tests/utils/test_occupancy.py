"""Admission counts same-instant departures, even after delivery has run."""

from random import Random

import pytest
import simpy

from ns.utils.occupancy import Occupancy
from ns.utils.schedule import call_at, to_ns


@pytest.mark.parametrize("delivery_first", [False, True])
def test_arrival_sees_a_full_buffer_in_either_order(delivery_first: bool) -> None:
    env = simpy.Environment()
    occupancy = Occupancy()
    occupancy.admit(500)
    seen: list[tuple[int, float]] = []

    def deliver(size: float) -> None:
        occupancy.depart(size, to_ns(env.now))

    def arrive(_: None) -> None:
        now = to_ns(env.now)
        packets = occupancy.packets_for_arrival(now)
        seen.append((packets, occupancy.bytes_for_arrival(now)))

    if delivery_first:
        call_at(env, 1, deliver, 500)
        call_at(env, 1, arrive, None)
    else:
        call_at(env, 1, arrive, None)
        call_at(env, 1, deliver, 500)
    env.run()
    assert seen == [(1, 500)]
    assert (occupancy.packet_count, occupancy.byte_size) == (0, 0)
    later = to_ns(env.now) + 1
    assert occupancy.packets_for_arrival(later) == 0
    assert occupancy.bytes_for_arrival(later) == 0


def test_tied_admissions_and_departures_match_a_list_of_packets() -> None:
    rng = Random(42)
    occupancy = Occupancy()
    resident: list[float] = []
    departures: list[tuple[int, float]] = []
    now = 0
    for _ in range(2000):
        now += rng.choice([0, 0, 0, 0, 1])
        if resident and rng.randrange(2):
            size = resident.pop(rng.randrange(len(resident)))
            departures.append((now, size))
            occupancy.depart(size, now)
        else:
            size = rng.choice([0, 1.5, 40, 512, 1500])
            resident.append(size)
            occupancy.admit(size)
        visible = resident + [size for time, size in departures if time == now]
        assert occupancy.packets_for_arrival(now) == len(visible)
        assert occupancy.bytes_for_arrival(now) == sum(visible)
        assert occupancy.packet_count == len(resident)
        assert occupancy.byte_size == sum(resident)


def test_fractional_packet_sizes_leave_zero_bytes_when_drained() -> None:
    occupancy = Occupancy()
    occupancy.admit(0.1)
    occupancy.admit(0.2)
    occupancy.depart(0.1, 1)
    occupancy.depart(0.2, 2)
    assert (occupancy.packet_count, occupancy.byte_size) == (0, 0)
    assert occupancy.packets_for_arrival(2) == 1
    assert occupancy.bytes_for_arrival(2) == 0.2
