"""Random Early Detection over the port's resident packet/byte occupancy."""

import math
import random

import simpy

from ns.port.port import Port
from ns.utils.schedule import Origin


class REDPort(Port):
    """A FIFO port with arrival-sampled RED and ordinary hard capacity admission.

    Each arrival samples resident bytes or packets before its own admission,
    including departures at this instant. Even a drop at the Port's qlimit or
    waiting_limit updates the EWMA with alpha = 2**(-weight_factor).

    Above min_threshold the drop probability rises linearly from zero toward
    max_probability. At max_threshold and above, the drop is certain. This
    simplified version of Floyd and Jacobson's Random Early Detection draws
    independently, without count correction, idle decay or ECN marking.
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
        self.max_probability = max_probability
        self.max_threshold = max_threshold
        self.min_threshold = min_threshold
        self.weight_factor = weight_factor
        self.average_queue_size = 0

    def _drop(self, depth: float, increment: float) -> bool:
        """Update the average even when capacity precludes a random draw."""
        alpha = 2**-self.weight_factor
        average = (1 - alpha) * self.average_queue_size + alpha * depth
        self.average_queue_size = average
        if super()._drop(depth, increment) or average >= self.max_threshold:
            return True
        if average <= self.min_threshold:
            return False
        probability = self.max_probability * (
            (average - self.min_threshold) / (self.max_threshold - self.min_threshold)
        )
        return random.uniform(0, 1) < probability
