"""A two rate three color marker (TrTCM) labels packets green, yellow or red.

    source --> TrTCM --> sink

The meter of RFC 2698 never delays or drops a packet. It has two buckets of byte
credit that fill at a steady rate: a committed one (CIR, the promised rate, size
CBS) and a peak one (PIR, size PBS). A packet that the peak bucket cannot cover is
red. Else, one that the committed bucket cannot cover is yellow, and takes credit
from the peak bucket only. Else it is green and takes from both. Both start full.

Here CIR = 2000 bit/s (250 bytes/s), CBS = 2000 bytes, PIR = 4000 bit/s (500
bytes/s) and PBS = 4000 bytes. A burst of 14 packets of 1000 bytes arrives, one
every second, so 8000 bit/s. The full buckets let the first ones pass as green and
yellow. Once the savings are gone, the peak bucket gains 500 bytes per second and
covers one packet in two; the others are red and take nothing. The committed bucket
gains 250 bytes per second and covers one packet in four, which is green. After 20 s
of silence both buckets are full again, and three more packets arrive.

The output shows each packet's arrival time and color, then the counts.

Output:

     time  color
      0 s  green
      1 s  green
      2 s  yellow
      3 s  yellow
      4 s  green
      5 s  yellow
      6 s  yellow
      7 s  red
      8 s  green
      9 s  red
     10 s  yellow
     11 s  red
     12 s  green
     13 s  red
     34 s  green
     35 s  green
     36 s  yellow
    green 7, yellow 6, red 4

    uv run python examples/trtcm.py
"""

from collections import Counter
from collections.abc import Generator

import simpy

from ns.packet.packet import Packet
from ns.utils.misc import TrTCM


class Printer:
    """Print and count the color of every packet that leaves the meter."""

    def __init__(self, env: simpy.Environment) -> None:
        self.env = env
        self.colors: Counter[str] = Counter()

    def put(self, packet: Packet) -> None:
        self.colors[str(packet.color)] += 1
        print(f"{self.env.now:3.0f} s  {packet.color}")


def source(env: simpy.Environment, meter: TrTCM) -> Generator[simpy.Event]:
    """Send a burst, pause, and send a short second burst, one packet per second."""
    number = 0
    for burst, pause in ((14, 0), (3, 20)):
        yield env.timeout(pause)
        for _ in range(burst):
            meter.put(Packet(env.now, 1000, number))  # 1000 bytes
            number += 1
            yield env.timeout(1)


def main() -> None:
    env = simpy.Environment()

    # Rates are in bits/s, bucket sizes in bytes.
    meter = TrTCM(env, pir=4000, pbs=4000, cir=2000, cbs=2000)
    meter.out = printer = Printer(env)

    print(" time  color")
    env.process(source(env, meter))
    env.run()

    print(", ".join(f"{color} {printer.colors[color]}" for color in ("green", "yellow", "red")))


if __name__ == "__main__":
    main()
