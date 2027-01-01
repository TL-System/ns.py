"""How do I share a link between groups, and then within each group? Two levels of DRR.

    video a (3) --> port --+
    video b (1) --> port --+--> DRR of video --(2)--+
                                                    +--> DRR of the link (12 Mbit/s)
    mail a  (1) --> port --+--> DRR of mail ---(1)--+
    mail b  (1) --> port --+

The numbers are weights. Video gets two thirds of the link and mail one third. Inside
video, a gets three quarters. So the four flows get 6, 2, 2 and 2 Mbit/s as long as all
of them send. A single scheduler with the weights 3, 1, 1 and 1 does the same.

Then video a stops. With two levels its share stays in the group, and video b gets all 8
Mbit/s of video. With one level all three flows that are left share it, 4 each.

A weight counts only where packets wait. The scheduler of a group is as fast as the
link, so without a limit it passes everything on, and the packets wait at the link in
their order of arrival. Then a and b of video get the same. Four credits keep all but
four packets of a group in front of its own scheduler.

Each flow offers 12 Mbit/s and has a port with 8 places. The place of a packet is free
when the last scheduler has sent it (`zero_downstream_buffer` and `zero_buffer`).

Output:

    Mbit/s                         video a       video b        mail a        mail b
    one level                    6.0 → 0.0     2.0 → 4.0     2.0 → 4.0     2.0 → 4.0
    two levels                   6.0 → 0.0     2.0 → 8.0     2.0 → 2.0     2.0 → 2.0
    two levels, no credits       4.0 → 0.0     4.0 → 8.0     2.0 → 2.0     2.0 → 2.0

    uv run python examples/two_level_shares.py
"""

import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.port.port import Port
from ns.scheduler.credit import Credit
from ns.scheduler.drr import DRRServer

RATE = 12e6
GROUPS = {"video": 2, "mail": 1}
FLOWS = {"video a": 3, "video b": 1, "mail a": 1, "mail b": 1}


def group(packet: Packet) -> str:
    return str(packet.flow_id).split()[0]


def run(levels: int, credits: int | None = None) -> dict[str, list[float]]:
    """Return the throughput of each flow in Mbit/s, before and after video a stops."""
    env = simpy.Environment()
    if levels == 1:
        link = DRRServer(env, RATE, FLOWS, zero_buffer=True)
    else:
        link = DRRServer(env, RATE, GROUPS, flow_classes=group, zero_buffer=True)
    link.out = sink = PacketSink(env)

    # The schedulers of the groups, in front of the one of the link.
    first = {}
    for name in GROUPS:
        weights = {flow: weight for flow, weight in FLOWS.items() if flow.startswith(name)}
        first[name] = DRRServer(
            env,
            RATE,
            weights,
            zero_buffer=True,
            zero_downstream_buffer=True,
            credit=Credit(credits, unit_bytes=1000) if credits is not None else None,
        )
        first[name].out = link

    for flow in FLOWS:
        end = 1 if flow == "video a" else 2
        source = DistPacketGenerator(
            env, flow, lambda: 8000 / RATE, lambda: 1000, finish=end, flow_id=flow
        )
        source.out = port = Port(env, rate=0, qlimit=8, zero_downstream_buffer=True)
        port.out = link if levels == 1 else first[flow.split()[0]]
    env.run(until=2)

    # Count what arrived in each second, without its first tenth.
    return {
        flow: [
            sum(start + 0.1 < time <= start + 1 for time in sink.arrivals[flow]) * 8000 / 0.9e6
            for start in (0, 1)
        ]
        for flow in FLOWS
    }


def main() -> None:
    runs = {
        "one level": run(1),
        "two levels": run(2, credits=4),
        "two levels, no credits": run(2),
    }
    print(f"{'Mbit/s':24}" + "".join(f"{flow:>14}" for flow in FLOWS))
    for name, rates in runs.items():
        cells = (f"{before:.1f} → {after:.1f}" for before, after in rates.values())
        print(f"{name:24}" + "".join(f"{cell:>14}" for cell in cells))


if __name__ == "__main__":
    main()
