"""Does a network that I build by hand give the same packets as Days, and do I see it if not?

    host 0 --link 0--> port 3 --link 3 (4 Gbit/s)--> port 4 --link 4--> host 1
                       one waiting place

Days is a network simulator written in Rust. The folder tests/reference/days/fifo has the record of
one of its runs: host 0 sends four packets of 1000 bytes, one each microsecond. The first switch port
needs 2 us for each and has one waiting place, so the third packet is lost.

This program builds the same network from parts of ns.py, records every departure and arrival, and
compares the three files with those of Days. Then it does so again with two waiting places, and prints
the first line that differs in each file. Packets have the numbers 0, 6, 12 and 18, because Days has
six processes that give out numbers in turn. `process_count=6` does the same here.

Output:

    waiting places: 1
      departures.csv equal
      arrivals.csv   equal
      packets.csv    equal
    waiting places: 2
      departures.csv Days  18,7100,3,3,4
                     ns.py  12,7100,3,3,4
      arrivals.csv   Days  12,3100,dropped,3,0
                     ns.py  12,3100,admitted,3,0
      packets.csv    Days  12,0,data,1000,0;3;4,1,0
                     ns.py  12,0,data,1000,0;3;4,3,0

    uv run python examples/record_and_compare.py
"""

import tempfile
from itertools import zip_longest
from pathlib import Path

import simpy

from ns.host.host import Host
from ns.packet.constant import ConstantSource
from ns.packet.sink import PacketSink
from ns.port.port import Port
from ns.port.wire import Wire
from ns.utils.recorder import Recorder
from ns.utils.schedule import Origin

DAYS = Path(__file__).parents[1] / "tests/reference/days/fifo"


def simulate(places: int, folder: Path) -> None:
    """Run the network with this many waiting places, and write its record."""
    env = simpy.Environment()
    rec = Recorder(env)
    host = Host(env, 8e9, origin=Origin(0), process_count=6)
    first = Port(env, 4e9, waiting_limit=places, origin=Origin(3))
    second = Port(env, 8e9, waiting_limit=places, origin=Origin(4))
    sink = PacketSink(env)

    # Each link: a tap where a packet leaves, 100 ns of wire, and a tap where it arrives.
    for sender, link, receiver, node in (
        (host, 0, first, 3),
        (first, 3, second, 4),
        (second, 4, sink, 1),
    ):
        wire = Wire(env, 100e-9, origin=sender.origin)
        sender.out = rec.departure(wire, link=link, source=link, target=node)
        end = "delivered" if receiver is sink else None
        wire.out = rec.arrival(receiver, link=link, node=node, disposition=end)

    source = ConstantSource(host, 1000, 1e-6, size=4000)
    source.out = rec.source(host.tx, route=[0, 3, 4])
    env.run(until=100e-6)
    rec.write(folder)


def main() -> None:
    for places in (1, 2):
        print(f"waiting places: {places}")
        with tempfile.TemporaryDirectory() as folder:
            simulate(places, Path(folder))
            for name in ("departures.csv", "arrivals.csv", "packets.csv"):
                days, ours = (DAYS / name).read_bytes(), (Path(folder) / name).read_bytes()
                if days == ours:
                    print(f"  {name:14} equal")
                    continue
                lines = zip_longest(days.decode().split(), ours.decode().split())
                a, b = next((a, b) for a, b in lines if a != b)
                print(f"  {name:14} Days  {a}\n{'ns.py':>22}  {b}")


if __name__ == "__main__":
    main()
