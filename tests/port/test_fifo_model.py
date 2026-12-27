"""Compare admission with a list of service and release times, including ties."""

from collections.abc import Callable
from random import Random
from typing import NamedTuple

import pytest
import simpy

from ns.packet.packet import Packet
from ns.port.port import Port
from ns.utils.retained_store import RetainedStore
from ns.utils.schedule import TIMER, Origin, call_at, seconds, to_ns


class Service(NamedTuple):
    packet: Packet
    start: int
    end: int
    release: int


@pytest.mark.parametrize("retain", [False, True])
@pytest.mark.parametrize("rate", [0, 8_000_000_000])
@pytest.mark.parametrize(
    "limit_bytes,qlimit,waiting_limit",
    [
        (False, 4, 0),
        (True, 13, None),
        (False, None, 2),
        (True, 9, 2),
    ],
)
def test_fifo_against_list(
    retain: bool,
    rate: int,
    limit_bytes: bool,
    qlimit: int | None,
    waiting_limit: int | None,
) -> None:
    rng = Random(3901)
    env = simpy.Environment()
    port = Port(
        env,
        rate,
        qlimit,
        limit_bytes,
        zero_downstream_buffer=retain,
        origin=Origin(1),
        waiting_limit=waiting_limit,
    )
    services: list[Service] = []
    departures: list[tuple[Packet, int]] = []
    delays = [rng.randrange(9) if retain else 0 for _ in range(240)]

    class Receiver:
        def put(
            self,
            packet: Packet,
            upstream_update: Callable[[Packet], None] | None = None,
            upstream_store: RetainedStore | None = None,
        ) -> None:
            now = to_ns(env.now)
            departures.append((packet, now))
            if retain:

                def release(item: Packet) -> None:
                    assert upstream_store is not None and upstream_update is not None
                    assert upstream_store.get(item) is item
                    upstream_update(item)

                call_at(env, now + delays[packet.packet_id], release, packet)

    def arrive(packet: Packet) -> None:
        now = to_ns(env.now)
        residents = [s.packet for s in services if s.release >= now]
        waiting = sum(s.start >= now for s in services)
        depth = sum(p.size for p in residents) if limit_bytes else len(residents)
        cost = packet.size if limit_bytes else 1
        full = (
            qlimit is not None
            and depth + cost > qlimit
            or bool(waiting_limit)
            and waiting >= waiting_limit
        )
        assert (port.put(packet) is None) == full
        if not full:
            start = max(now, services[-1].end) if services else now
            # At 8 Gbit/s each byte takes exactly one nanosecond.
            end = start + int(packet.size) if rate else now
            services.append(Service(packet, start, end, end + delays[packet.packet_id]))

    def observe(now: int) -> None:
        # After all releases the readout no longer includes departures at now.
        residents = [s.packet for s in services if s.release > now]
        assert port.packet_count == len(residents)
        assert port.byte_size == sum(p.size for p in residents)
        if retain:
            assert port.store.items == residents
        busy = [s.packet for s in services if s.start <= now < s.end]
        assert port.busy == len(busy)
        assert port.busy_packet_size == sum(p.size for p in busy)

    port.out = Receiver()
    now = 0
    before, after = Origin(0), Origin(2)
    for i in range(len(delays)):
        now += rng.choice([0, 0, 0, 1, 2, 3])
        packet = Packet(seconds(now), rng.randrange(6), i)
        origin = before if now % 2 else after
        call_at(env, now, arrive, packet, key=origin.draw())
        call_at(env, now, observe, now, priority=TIMER)
    env.run()
    assert 0 < port.packets_dropped == len(delays) - len(services)
    assert port.packets_received == len(delays)
    assert departures == [(s.packet, s.end) for s in services]
    assert port.packet_count == port.byte_size == 0
    assert not port.store.items
