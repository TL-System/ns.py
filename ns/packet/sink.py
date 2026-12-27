"""
Implements a PacketSink, designed to record both arrival times and waiting times
from the incoming packets.

By default, it records absolute arrival times, but it can also be initialized to
record inter-arrival times.

A sink is the end of a path: packets put into it go no further. Its statistics
are kept separately for each flow (or each source), so each one is a dictionary
whose key is a flow ID (or a source).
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

    After a run, read these dictionaries, each indexed by flow ID or source.
    Times are in seconds and sizes in bytes. Reading a missing key yields an
    empty list or zero.

    - `packets_received`, `bytes_received`: totals.
    - `first_arrival`, `last_arrival`: times of the first and latest packet.
    - `arrivals`: a list with one arrival time, or inter-arrival time, per packet
      (only with `rec_arrivals`).
    - `waits`, `packet_sizes`, `packet_times`, `perhop_times`: lists with one
      entry per packet (only with `rec_waits`): its delay, its size, when it was
      generated, and a copy of its `perhop_time` dictionary (element ID to the
      time it arrived there).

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
        # A SimPy store that this class itself does not use.
        self.store = simpy.Store(env)
        self.env = env

        # One already finished event, returned for every packet, so a sending
        # process can `yield` it and carry on at once.
        self._accepted = processed(env)

        # What to record.
        self.rec_waits = rec_waits
        self.rec_flow_ids = rec_flow_ids
        self.rec_arrivals = rec_arrivals
        self.absolute_arrivals = absolute_arrivals

        # Per-packet samples: delays and arrival times in seconds.
        self.waits = dd(list)
        self.arrivals = dd(list)

        # Running totals: packets and bytes.
        self.packets_received = dd(lambda: 0)
        self.bytes_received: dd[Hashable, float] = dd(lambda: 0)

        # More per-packet samples, in step with `waits`.
        self.packet_sizes = dd(list)
        self.packet_times = dd(list)
        self.perhop_times = dd(list)

        # Arrival times of the first and the latest packet, in seconds.
        self.first_arrival: dd[Hashable, float] = dd(lambda: 0)
        self.last_arrival: dd[Hashable, float] = dd(lambda: 0)

        self.debug = debug

    def put(self, packet: Packet) -> simpy.Event | None:
        """Record an arrival and return the shared event. Subclasses may drop."""
        now = self.env.now

        # The key under which this packet is counted.
        if self.rec_flow_ids:
            rec_index = packet.flow_id
        else:
            rec_index = packet.src

        # The delay is measured from when the packet was generated.
        if self.rec_waits:
            self.waits[rec_index].append(self.env.now - packet.time)
            self.packet_sizes[rec_index].append(packet.size)
            self.packet_times[rec_index].append(packet.time)

            # Keep arrival observations stable if this packet later traverses
            # another port or is retransmitted with new per-hop metadata.
            self.perhop_times[rec_index].append(packet.perhop_time.copy())

        # Record the arrival time, turned into a gap since the previous arrival
        # if asked for.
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
            print(f"At time {now:.2f}, packet {packet.packet_id} in flow {packet.flow_id} arrived.")

            # Throughput over the last ten arrivals. They span nine intervals,
            # so the bytes of the first of the ten are left out.
            if self.rec_waits and len(self.packet_sizes[rec_index]) >= 10:
                bytes_received = sum(self.packet_sizes[rec_index][-9:])

                # Generation time plus delay is the arrival time of that first one.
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

        # Count the packet, after the test above for a first arrival.
        self.packets_received[rec_index] += 1
        self.bytes_received[rec_index] += packet.size
        return self._accepted
