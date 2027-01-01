"""How can one program run with other values, without a change to the program?

    config_file.yml:  rate, places, packets  -->  Config().params  -->  the network

`Config` reads a YAML file once, and every part of a program sees the same values. Here ten packets
of 1000 bytes reach a port at once. The file says how fast the port sends, and how many it can hold.

To try other values, copy the file, change it, and name it in the environment:

    config_file=mine.yml uv run python examples/config_file.py

Without this variable a program takes the file after `-c`, or config.yml in the current folder. This
one sets the variable itself if it is missing.

Output:

    8 Mbit/s, 4 places: 4 of 10 packets arrive, the last after 4 ms

    uv run python examples/config_file.py
"""

import os
from pathlib import Path

import simpy

from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.port.port import Port
from ns.utils.config import Config


def main() -> None:
    os.environ.setdefault("config_file", str(Path(__file__).with_suffix(".yml")))
    params = Config().params

    env = simpy.Environment()
    port = Port(env, params.rate, qlimit=params.places)
    port.out = sink = PacketSink(env)
    for number in range(params.packets):
        port.put(Packet(env.now, 1000, number))
    env.run()

    arrived, last = sink.packets_received[0], sink.arrivals[0][-1]
    print(
        f"{params.rate / 1e6:g} Mbit/s, {params.places} places: {arrived} of {params.packets} "
        f"packets arrive, the last after {last * 1e3:g} ms"
    )


if __name__ == "__main__":
    main()
