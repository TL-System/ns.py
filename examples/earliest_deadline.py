"""How do I keep packets in an order of my own? `TaggedStore`: the nearest deadline first.

    3 cameras --> store, ordered by deadline --> sender (1 ms per packet)

A `simpy.Store` gives its items back in the order in which they came. A `TaggedStore`
takes pairs of a tag and an item, and gives back the item with the smallest tag. The tag
here is the time by which a packet must be sent, which is "earliest deadline first".

Three packets come at once and each takes 1 ms. In order of arrival, the third one is
ready at 3 ms and misses its deadline of 2 ms. In order of deadline all three are in time.

Output:

    in order of arrival
      garden  due 9 ms, sent at 1 ms  in time
      street  due 5 ms, sent at 2 ms  in time
      door    due 2 ms, sent at 3 ms  TOO LATE
    in order of deadline
      door    due 2 ms, sent at 1 ms  in time
      street  due 5 ms, sent at 2 ms  in time
      garden  due 9 ms, sent at 3 ms  in time

    uv run python examples/earliest_deadline.py
"""

from collections.abc import Generator
from typing import Any

import simpy

from ns.packet.packet import Packet
from ns.utils.taggedstore import TaggedStore

# The name of each camera, and its deadline in milliseconds.
CAMERAS = (("garden", 9), ("street", 5), ("door", 2))


def sender(env: simpy.Environment, store: Any) -> Generator[simpy.Event, Any]:
    """Take one packet after the other, and say whether it was in time."""
    while True:
        packet = yield store.get()
        yield env.timeout(1e-3)
        now = env.now * 1e3
        verdict = "in time" if now <= packet.payload else "TOO LATE"
        print(f"  {packet.flow_id:6}  due {packet.payload} ms, sent at {now:.0f} ms  {verdict}")


def main() -> None:
    for by_deadline in (False, True):
        print("in order of deadline" if by_deadline else "in order of arrival")
        env = simpy.Environment()
        store: Any = TaggedStore(env) if by_deadline else simpy.Store(env)

        for name, deadline in CAMERAS:
            packet = Packet(env.now, 1000, 0, flow_id=name, payload=deadline)
            store.put((deadline, packet) if by_deadline else packet)

        env.process(sender(env, store))
        env.run()


if __name__ == "__main__":
    main()
