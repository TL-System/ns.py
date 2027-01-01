"""How do I repeat a lost packet? The oldest protocol, with the `Timer` of ns.py.

    sender --> port (8 Mbit/s) --> wire (2 ms, loses packet 1 once) --> receiver
       ^                                                                   |
       +----------------------------- ACK, 2 ms ---------------------------+

Stop-and-wait sends one packet and waits for its ACK. If the ACK does not come within
10 ms, the timer calls a function, which sends the packet again.

A packet of 1000 bytes needs 1 ms to send, 2 ms to travel, and its ACK 2 ms back. So
packet 0 is acknowledged at 5 ms. Packet 1 leaves at 5 ms and is lost. The timer expires
at 15 ms, and its second copy is acknowledged at 20 ms. Packet 2 is done at 25 ms. An ACK
stops the timer, so there is only one timeout.

Output:

       5 ms  packet 0 acknowledged
      15 ms  timeout, send packet 1 again
      20 ms  packet 1 acknowledged
      25 ms  packet 2 acknowledged

    uv run python examples/stop_and_wait.py
"""

import simpy

from ns.packet.packet import Packet
from ns.port.port import Port
from ns.port.wire import Wire
from ns.utils.timer import Timer

TIMEOUT = 10e-3


class Sender:
    """Send `count` packets, each after the ACK of the one before."""

    def __init__(self, env: simpy.Environment, out: Port, count: int) -> None:
        self.env, self.out, self.count = env, out, count
        self.number = 0
        self.timer = Timer(env, 0, self.expired, TIMEOUT)
        self.send()

    def send(self) -> None:
        self.timer.restart(TIMEOUT)
        self.out.put(Packet(self.env.now, 1000, self.number))

    def expired(self, timer_id: int) -> None:
        print(f"{self.env.now * 1e3:4.0f} ms  timeout, send packet {self.number} again")
        self.send()

    def put(self, ack: Packet) -> None:
        """An ACK arrives. Here it is the packet itself, sent back."""
        print(f"{self.env.now * 1e3:4.0f} ms  packet {ack.packet_id} acknowledged")
        self.number += 1
        if self.number < self.count:
            self.send()
        else:
            self.timer.cancel()


def main() -> None:
    env = simpy.Environment()
    losses = iter([False, True, False, False])  # the second transmission is lost

    port = Port(env, 8e6)
    port.out = there = Wire(env, 2e-3, loss_dist=lambda packet_id: next(losses))
    there.out = back = Wire(env, 2e-3)
    back.out = Sender(env, port, count=3)
    env.run()


if __name__ == "__main__":
    main()
