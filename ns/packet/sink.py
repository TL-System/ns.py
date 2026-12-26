"""
Implements a PacketSink, designed to record both arrival times and waiting times
from the incoming packets.

By default, it records absolute arrival times, but it can also be initialized to
record inter-arrival times.
"""

from collections import defaultdict as dd
from collections.abc import Hashable

import simpy

from ns.packet.packet import Packet
from ns.utils.schedule import processed


class PacketSink:
    """A PacketSink is designed to record both arrival times and waiting times from the incoming
    packets. By default, it records absolute arrival times, but it can also be initialized to record
    inter-arrival times.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment
    rec_arrivals: bool
        if True, keep arrival samples. Packet/byte counters and first/last arrival
        times are maintained even when sample recording is disabled.
    absolute_arrivals: bool
        if True absolute arrival times will be recorded, otherwise the time between
        consecutive arrivals is recorded per flow/source. The first interval
        starts at simulation time zero.
    rec_waits: bool
        if True, record env.now - packet.time: end-to-end delay, including
        serialization and propagation, rather than queue waiting time alone.
    rec_flow_ids: bool
        if True, the flow IDs that the packets are used as the index for recording;
        otherwise, the 'src' field in the packets are used
    debug: bool
        If True, prints more verbose debug information.
    """

    def __init__(
        self,
        env: simpy.Environment,
        rec_arrivals: bool = True,
        absolute_arrivals: bool = True,
        rec_waits: bool = True,
        rec_flow_ids: bool = True,
        debug: bool = False,
    ) -> None:
        self.store = simpy.Store(env)
        self.env = env
        self._accepted = processed(env)
        self.rec_waits = rec_waits
        self.rec_flow_ids = rec_flow_ids
        self.rec_arrivals = rec_arrivals
        self.absolute_arrivals = absolute_arrivals
        self.waits = dd(list)
        self.arrivals = dd(list)
        self.packets_received = dd(lambda: 0)
        self.bytes_received: dd[Hashable, float] = dd(lambda: 0)
        self.packet_sizes = dd(list)
        self.packet_times = dd(list)
        self.perhop_times = dd(list)

        self.first_arrival: dd[Hashable, float] = dd(lambda: 0)
        self.last_arrival: dd[Hashable, float] = dd(lambda: 0)

        self.debug = debug

    def put(self, packet: Packet) -> simpy.Event | None:
        """Record an arrival and return the shared event. Subclasses may drop."""
        now = self.env.now

        if self.rec_flow_ids:
            rec_index = packet.flow_id
        else:
            rec_index = packet.src

        if self.rec_waits:
            self.waits[rec_index].append(self.env.now - packet.time)
            self.packet_sizes[rec_index].append(packet.size)
            self.packet_times[rec_index].append(packet.time)
            # Keep arrival observations stable if this packet later traverses
            # another port or is retransmitted with new per-hop metadata.
            self.perhop_times[rec_index].append(packet.perhop_time.copy())

        if self.rec_arrivals:
            self.arrivals[rec_index].append(now)
            if not self.absolute_arrivals:
                self.arrivals[rec_index][-1] = now - self.last_arrival[rec_index]

        # A count, rather than a zero timestamp sentinel, also handles a first
        # arrival at t=0. Update last_arrival after computing inter-arrival time.
        if self.packets_received[rec_index] == 0:
            self.first_arrival[rec_index] = now
        self.last_arrival[rec_index] = now

        if self.debug:
            print(
                f"At time {now:.2f}, packet {packet.packet_id} in "
                f"flow {packet.flow_id} arrived."
            )
            if self.rec_waits and len(self.packet_sizes[rec_index]) >= 10:
                bytes_received = sum(self.packet_sizes[rec_index][-9:])
                time_elapsed = self.env.now - (
                    self.packet_times[rec_index][-10] + self.waits[rec_index][-10]
                )
                # Ten simultaneous arrivals have no elapsed measurement window.
                # Do not turn optional debug output into a division-by-zero error.
                if time_elapsed > 0:
                    print(
                        f"Average throughput (last 10 packets): "
                        f"{(float(bytes_received) / time_elapsed):.2f} bytes/second."
                    )

        self.packets_received[rec_index] += 1
        self.bytes_received[rec_index] += packet.size
        return self._accepted
