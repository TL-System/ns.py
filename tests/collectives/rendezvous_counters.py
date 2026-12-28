"""The clear-to-send rule as NCCL writes it: counters at the two ends of a connection.

`ns/collectives/rendezvous.py` states the same rule as lists of what each chunk waits for. This is a
second form of it, taken from the progress functions of NCCL (`sendProxyProgress` and
`recvProxyProgress` in src/transport/net.cc, v2.32.7-1). The tests drive it with the events of a run
and compare what it does with what the run did.
"""

from dataclasses import dataclass, field


@dataclass
class ReceiverEnd:
    """The receiver of a connection with `count` chunks."""

    slots: int
    consume_ns: int
    count: int
    opened: bool = False
    posted: int = 0  # Chunks with a slot, and so with a clear-to-send.
    arrived: set[int] = field(default_factory=set)
    consumed: int = 0
    copying: bool = False

    def enter(self) -> list[tuple[str, int]]:
        self.opened = True
        return self._settle()

    def delivered(self, i: int) -> list[tuple[str, int]]:
        # No run delivers a chunk without a slot, or one twice.
        if not self.consumed <= i < self.posted or i in self.arrived:
            return []
        self.arrived.add(i)
        return self._settle()

    def copied(self) -> list[tuple[str, int]]:
        if not self.copying or self.consumed not in self.arrived:
            return []
        self.arrived.remove(self.consumed)
        self.consumed += 1
        self.copying = False
        return self._settle()

    def _settle(self) -> list[tuple[str, int]]:
        actions = []

        # Empty the slots, oldest first: at once, or one at a time.
        if self.consume_ns == 0:
            while self.consumed in self.arrived:
                self.arrived.remove(self.consumed)
                self.consumed += 1
        elif not self.copying and self.consumed in self.arrived:
            self.copying = True
            actions.append(("copy", self.consumed))

        # A clear-to-send for each chunk that now has a slot.
        while self.opened and self.posted < min(self.count, self.consumed + self.slots):
            actions.append(("cts", self.posted))
            self.posted += 1
        return actions


@dataclass
class SenderEnd:
    """The sender of a connection with `count` chunks."""

    slots: int
    count: int
    ready: int = 0  # Chunks whose data is there.
    granted: set[int] = field(default_factory=set)
    started: int = 0
    acked: set[int] = field(default_factory=set)
    done: int = 0

    def data(self, n: int) -> list[tuple[str, int]]:
        self.ready = max(self.ready, min(n, self.count))
        return self._start()

    def cts(self, i: int) -> list[tuple[str, int]]:
        if not self.started <= i < self.count or i in self.granted:
            return []
        self.granted.add(i)
        return self._start()

    def ack(self, i: int) -> list[tuple[str, int]]:
        if not self.done <= i < self.started or i in self.acked:
            return []
        self.acked.add(i)
        while self.done in self.acked:
            self.acked.remove(self.done)
            self.done += 1
        return self._start()

    def _start(self) -> list[tuple[str, int]]:
        actions = []
        while (
            self.started < self.ready
            and self.started in self.granted
            and self.started < self.done + self.slots
        ):
            self.granted.remove(self.started)
            actions.append(("send", self.started))
            self.started += 1
        return actions
