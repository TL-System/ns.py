"""Compare each scheduler with a list of waiting arrivals and a free-link clock."""

from fractions import Fraction
from random import Random
from typing import NamedTuple

import pytest
import simpy

from ns.packet.packet import Packet
from ns.scheduler.drr import DRRServer
from ns.scheduler.sp import SPServer
from ns.scheduler.virtual_clock import VirtualClockServer
from ns.scheduler.wfq import WFQServer
from ns.scheduler.wrr import WRRServer
from ns.utils.schedule import call_at, seconds, to_ns


# At this bit rate one nanosecond transmits exactly 1000 bytes.
RATE = 8_000_000_000_000
SERVERS = {
    "sp": SPServer,
    "drr": DRRServer,
    "wrr": WRRServer,
    "wfq": WFQServer,
    "vc": VirtualClockServer,
}


class Arrival(NamedTuple):
    time: int
    id: int
    cls: int
    size: int


class Fluid:
    """Count unserved bytes per class in a fluid link, independent of packet order."""

    def __init__(self, weights: list[int]) -> None:
        self.weights = weights
        self.remaining = [Fraction(0) for _ in weights]
        self.clock = Fraction(0)
        self.last = 0

    def tag(self, packet: Arrival) -> Fraction:
        work = Fraction(1000 * (packet.time - self.last))
        while work and any(self.remaining):
            active = [i for i, size in enumerate(self.remaining) if size]
            total = sum(self.weights[i] for i in active)
            first = min(self.remaining[i] / self.weights[i] for i in active)
            step = min(work / total, first)
            for i in active:
                self.remaining[i] -= step * self.weights[i]
            self.clock += step
            work -= step * total
        self.last = packet.time
        self.remaining[packet.cls] += packet.size
        return self.clock + self.remaining[packet.cls] / self.weights[packet.cls]


def model(
    name: str,
    arrivals: list[Arrival],
    weights: list[int],
    limit: int,
) -> tuple[list[bool], list[tuple[int, int]]]:
    pending = arrivals.copy()
    waiting: list[Arrival] = []
    accepted: list[bool] = []
    departures: list[tuple[int, int]] = []
    now = 0

    tags: dict[Arrival, float | Fraction] = {}
    fluid = Fluid(weights)
    clocks = [0.0] * len(weights)
    # WRR expands each class into one slot per packet. DRR keeps byte balances.
    slots = [i for i, weight in enumerate(weights) for _ in range(weight)]
    quantum = [1500 * weight // min(weights) for weight in weights]
    credit = [0] * len(weights)
    cursor = 0

    while pending or waiting:
        if not waiting:
            now = max(now, pending[0].time)
        # Arrivals up through this instant see the queue before the next choice.
        while pending and pending[0].time <= now:
            p = pending.pop(0)
            accepted.append(limit == 0 or len(waiting) < limit)
            if not accepted[-1]:
                continue
            waiting.append(p)
            if name == "wfq":
                tags[p] = fluid.tag(p)
            elif name == "vc":
                # Reserved time in seconds, eight bits per packet byte.
                tick = weights[p.cls] / RATE
                clocks[p.cls] = max(clocks[p.cls], seconds(p.time)) + 8 * p.size * tick
                tags[p] = clocks[p.cls]

        if name == "sp":
            chosen = max(waiting, key=lambda p: weights[p.cls])
        elif name == "wrr":
            while not any(p.cls == slots[cursor] for p in waiting):
                cursor = (cursor + 1) % len(slots)
            chosen = next(p for p in waiting if p.cls == slots[cursor])
            cursor = (cursor + 1) % len(slots)
        elif name == "drr":
            # Keep only the first arrival of each class. Try all affordable
            # heads from the cursor onward before any new round of grants.
            heads = {p.cls: p for p in reversed(waiting)}
            while True:
                ready = [
                    c for c, p in heads.items() if c >= cursor and p.size <= credit[c]
                ]
                if ready:
                    cursor = min(ready)
                    break
                cursor = 0
                for c, p in heads.items():
                    if p.size > credit[c]:
                        credit[c] += quantum[c]
            chosen = heads[cursor]
            credit[cursor] -= chosen.size
            if sum(p.cls == cursor for p in waiting) == 1:
                credit[cursor] = 0
        else:
            chosen = min(waiting, key=tags.__getitem__)
        waiting.remove(chosen)
        now += (chosen.size + 999) // 1000
        departures.append((chosen.id, now))
    return accepted, departures


@pytest.mark.parametrize("name", SERVERS)
@pytest.mark.parametrize("limit", [0, 1, 7])
def test_random_tied_arrivals_match_list_model(name: str, limit: int) -> None:
    for seed in range(12):
        rng = Random(seed)
        weights = [rng.randint(1, 8) for _ in range(4)]
        arrivals: list[Arrival] = []
        time = 0
        for i in range(100):
            time += rng.choice([0, 0, 1, 1, 2, 3, 5, 15])
            size = rng.choice([250, 500, 1000, 1500, 2000, 3000, 4500, 6857])
            # Descending IDs make a packet-ID tie break observable.
            arrivals.append(Arrival(time, 100 - i, rng.randrange(4), size))

        env = simpy.Environment()
        values = [w / RATE for w in weights] if name == "vc" else weights
        server = SERVERS[name](env, RATE, values, waiting_limit=limit)
        decisions: list[bool] = []
        departures: list[tuple[int, int]] = []

        def arrive(p: Arrival) -> None:
            packet = Packet(env.now, p.size, p.id, flow_id=p.cls)
            decisions.append(server.put(packet) is not None)

        class Sink:
            def put(self, packet: Packet) -> None:
                departures.append((packet.packet_id, to_ns(env.now)))

        server.out = Sink()
        for arrival in arrivals:
            call_at(env, arrival.time, arrive, arrival)
        env.run()
        assert (decisions, departures) == model(name, arrivals, weights, limit), seed
        assert server.packets_received == len(arrivals)
        assert server.packets_dropped == decisions.count(False)
        assert server.total_packets() == 0 and server.packet_in_service() is None
        assert all(server.size(c) == server.byte_size(c) == 0 for c in range(4))
