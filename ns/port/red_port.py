"""Random Early Detection over the port's resident packet/byte occupancy.

A plain port drops packets only when its buffer is full. Random Early Detection
(RED) starts to drop some at random before that, more often the fuller the
buffer is on average, so that senders slow down early.
"""

import math
import random

import simpy

from ns.port.port import Port
from ns.utils.schedule import Origin


class REDPort(Port):
    """A FIFO port with arrival-sampled RED and ordinary hard capacity admission.

    Each arrival samples resident bytes or packets before its own admission,
    including departures at this instant. Even a drop at the Port's qlimit or
    waiting_limit updates the EWMA with alpha = 2**(-weight_factor). An EWMA
    (exponentially weighted moving average) moves a fraction alpha of the way
    from its old value to each new sample.

    Above min_threshold the drop probability rises linearly from zero toward
    max_probability. At max_threshold and above, the drop is certain. This
    simplified version of Floyd and Jacobson's Random Early Detection draws
    independently, without count correction, idle decay or ECN marking. So
    drops are not spaced out evenly, the average does not fall while no packets
    arrive, and packets are dropped rather than marked as congested.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    rate: float
        link rate in bits/s. Zero means that sending takes no time.
    max_threshold: int
        average occupancy at which every arrival is dropped, in packets, or in
        bytes if limit_bytes.
    min_threshold: int
        average occupancy up to which RED drops nothing, in the same unit.
    max_probability: float
        drop probability, from 0 to 1, approached just below max_threshold.
    weight_factor: int
        sets alpha = 2**(-weight_factor). Defaults to 9, which is 1/512.
    element_id: int, str or None
        key for arrival times in packet.perhop_time. Defaults to None.
    qlimit: int or None
        hard buffer limit in packets, or in bytes if limit_bytes. Defaults to
        None, which is unlimited.
    limit_bytes: bool
        whether qlimit, the thresholds and the average are in bytes. Defaults
        to False.
    zero_downstream_buffer: bool
        whether packets keep their place until a later stage releases them.
        Defaults to False.
    debug: bool
        whether to print drops and queue lengths. Defaults to False.
    origin: Origin or None
        orders events at the same nanosecond. Defaults to None, which creates
        a new one.
    waiting_limit: int or None
        limit in packets on those not yet in service. Defaults to None, which,
        like zero, is unlimited.
    """

    def __init__(
        self,
        env: simpy.Environment,
        rate: float,
        max_threshold: int,
        min_threshold: int,
        max_probability: float,
        weight_factor: int = 9,
        element_id: int | str | None = None,
        qlimit: int | None = None,
        limit_bytes: bool = False,
        zero_downstream_buffer: bool = False,
        debug: bool = False,
        origin: Origin | None = None,
        waiting_limit: int | None = None,
    ) -> None:
        # Refuse settings that make no sense: infinities and NaN, a negative
        # rate or weight, thresholds out of order, or a probability outside 0..1.
        if (
            not all(
                math.isfinite(value)
                for value in (
                    rate,
                    min_threshold,
                    max_threshold,
                    max_probability,
                    weight_factor,
                )
            )
            or rate < 0
            or not 0 <= min_threshold < max_threshold
            or not 0 <= max_probability <= 1
            or weight_factor < 0
            or qlimit is not None
            and (not math.isfinite(qlimit) or qlimit < 0)
        ):
            raise ValueError(
                "Invalid RED rate, thresholds, probability, weight or capacity"
            )

        # Everything about queueing and sending is the ordinary FIFO port.
        super().__init__(
            env,
            rate,
            element_id=element_id,
            qlimit=qlimit,
            limit_bytes=limit_bytes,
            zero_downstream_buffer=zero_downstream_buffer,
            debug=debug,
            origin=origin,
            waiting_limit=waiting_limit,
        )

        # The drop curve.
        self.max_probability = max_probability
        self.max_threshold = max_threshold
        self.min_threshold = min_threshold

        # The average occupancy, and how slowly it follows new samples.
        self.weight_factor = weight_factor
        self.average_queue_size = 0

    def _drop(self, depth: float, increment: float) -> bool:
        """Decide whether to drop an arrival that finds `depth` in the buffer.

        This replaces the plain port's test, which `accepts` calls once for
        every arrival. Update the average even when capacity precludes a random
        draw.
        """
        # Blend the new sample into the running average.
        alpha = 2**-self.weight_factor
        average = (1 - alpha) * self.average_queue_size + alpha * depth
        self.average_queue_size = average

        # Certain drops: no room in the buffer, or too full on average.
        if super()._drop(depth, increment) or average >= self.max_threshold:
            return True

        # Certain admission: the queue is short on average.
        if average <= self.min_threshold:
            return False

        # In between, the probability grows in a straight line with the average.
        probability = self.max_probability * (
            (average - self.min_threshold) / (self.max_threshold - self.min_threshold)
        )

        return random.uniform(0, 1) < probability
