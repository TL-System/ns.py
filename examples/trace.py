"""Replay a recorded packet trace, instead of generating traffic at random.

    trace file --> TracePacketGenerator --> port (8 Mbit/s) --> sink

A trace is a text file with one packet per line: flow ID, packet ID, time in
seconds and size in bytes. It can come from a real network, or from a script such
as this one, which writes a short trace into a temporary file first. The generator
sends each packet at the time that its line gives.

At 8 Mbit/s a byte takes 1 µs, so 1000 bytes take 1 ms. The first three packets
arrive together, and each waits for those before it: they are done after 1, 1.5 and
2.5 ms. The fourth finds the port idle. The fifth comes 0.5 ms later, when the
fourth is half done, so it waits for 0.5 ms before its own 1 ms.

The output shows when each packet was sent and received, and the time between.

Output:

    flow  packet  bytes  sent (ms)  received (ms)  delay (ms)
       0       0   1000        0.0            1.0         1.0
       1       0    500        0.0            1.5         1.5
       0       1   1000        0.0            2.5         2.5
       1       1   1000        5.0            6.0         1.0
       0       2   1000        5.5            7.0         1.5

    uv run python examples/trace.py
"""

import tempfile
from pathlib import Path

import simpy

from ns.packet.packet import Packet
from ns.packet.trace_generator import TracePacketGenerator
from ns.port.port import Port

# One packet per line: flow ID, packet ID, time (seconds), size (bytes). The times
# must not go back. Lines with the same time are sent in the order of the file.
TRACE = """\
0 0 0.0    1000
1 0 0.0     500
0 1 0.0    1000
1 1 0.005  1000
0 2 0.0055 1000
"""


class PrintingSink:
    """Print each packet that arrives. Anything with a `put` method can be a sink."""

    def __init__(self, env: simpy.Environment) -> None:
        self.env = env

    def put(self, packet: Packet) -> None:
        # Seconds to milliseconds. `packet.time` is when the packet was sent.
        sent, received = packet.time * 1000, self.env.now * 1000
        print(
            f"{packet.flow_id:4}  {packet.packet_id:6}  {packet.size:5}  {sent:9.1f}"
            f"  {received:13.1f}  {received - sent:10.1f}"
        )


def main() -> None:
    env = simpy.Environment()

    with tempfile.TemporaryDirectory() as folder:
        trace = Path(folder) / "trace.txt"
        trace.write_text(TRACE)

        source = TracePacketGenerator(env, "trace", trace)
        source.out = port = Port(env, rate=8e6)
        port.out = PrintingSink(env)

        print("flow  packet  bytes  sent (ms)  received (ms)  delay (ms)")

        # The file is read line by line during the run, so run inside the `with`.
        env.run()


if __name__ == "__main__":
    main()
