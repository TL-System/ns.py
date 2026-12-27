"""Stationary Markov chains and batch Markovian interarrival samples.

Real traffic is often bursty: busy spells alternate with quiet ones. A
"Markov-modulated" source models this with a hidden state, called the phase,
that jumps at random between a few values. The current phase decides how soon
the next packet is likely to come. An "on/off" source is the simplest case: it
sends while in the on phase and is silent in the off phase.

A Markovian arrival process (MAP) describes such a source with square matrices
of rates, one row and column per phase, in events per second.

- D0[i][j], for i != j, is the rate of jumping from phase i to j without a
  packet. Such a jump is called "silent". The diagonal entry D0[i][i] is minus
  the total rate at which anything happens in phase i.
- D1[i][j] is the rate of an arrival that also moves the phase from i to j,
  where j may equal i.

In a batch Markovian arrival process (BMAP) there are more matrices, and an
arrival from Dk brings k packets at once.

A continuous-time Markov chain (CTMC) is such a phase that jumps at random
times, and a discrete-time one (DTMC) jumps in steps. The "stationary"
distribution says which fraction of the time, or of the steps, is spent in each
phase in the long run.

The random draws come from NumPy, so `numpy.random.seed` makes them repeatable.
"""

from collections.abc import Iterator, Sequence
from typing import Any, cast

import numpy as np
from numpy.random import rand
from numpy.typing import ArrayLike, NDArray

# How far a row sum may be from its exact value, to allow for rounding.
PRECISION_VALUE = 1e-5


def _square_matrix(matrix: ArrayLike) -> NDArray[np.float64]:
    """Use floating-point arithmetic and reject undefined transition tables."""
    matrix = np.asarray(matrix, dtype=float)

    if (
        matrix.ndim != 2
        or matrix.shape[0] == 0
        or matrix.shape[0] != matrix.shape[1]
        or not np.all(np.isfinite(matrix))
    ):
        raise ValueError("transition matrix must be finite, nonempty and square.")

    return matrix


def solve_CTMC(Q: ArrayLike) -> NDArray[np.float64]:
    """Return row vector pi satisfying pi Q = 0 and sum(pi) = 1.

    pi is the stationary distribution of the chain with rate matrix Q: in it, the
    flow of probability into each phase equals the flow out of it.

    Q has nonnegative off-diagonal rates and zero row sums. Accepted row-sum
    rounding is repaired in the diagonal, preserving off-diagonal rates.
    A nonunique distribution needs a caller-chosen initial phase instead.
    """
    Q = _square_matrix(Q)

    # Check the signs and the row sums.
    off_diagonal = Q - np.diag(np.diag(Q))
    if (
        np.any(off_diagonal < 0)
        or np.any(np.diag(Q) > 0)
        or np.any(abs(Q.sum(axis=1)) > PRECISION_VALUE)
    ):
        raise ValueError("invalid CTMC rates or nonzero row sum.")

    # Rebuild the diagonal so that each row sums to zero.
    Q = off_diagonal - np.diag(off_diagonal.sum(axis=1))

    # Replace one redundant balance equation with the normalization equation.
    A = Q.copy()
    A[:, 0] = 1
    b = np.zeros((Q.shape[0], 1))
    b[0] = 1

    # pi A = b is the same as A' pi' = b', where ' means transposed.
    try:
        stationary = np.linalg.solve(A.T, b).T
    except np.linalg.LinAlgError as error:
        raise ValueError("stationary distribution is not unique.") from error
    if np.min(stationary) < -PRECISION_VALUE:
        raise ValueError("stationary solve produced invalid probabilities.")

    # A transient phase's zero mass can round slightly negative in the solve.
    # (A transient phase is one that the chain eventually leaves for good.)
    stationary = np.maximum(stationary, 0)
    return stationary / stationary.sum()


def solve_DTMC(P: ArrayLike) -> NDArray[np.float64]:
    """Return stationary probabilities, normalizing accepted row-sum rounding.

    P[i][j] is the probability that the next step goes from phase i to j.
    """
    P = _square_matrix(P)
    if np.any(P < 0) or np.any(abs(P.sum(axis=1) - 1) > PRECISION_VALUE):
        raise ValueError("invalid DTMC probabilities or row sum.")
    P = P / P.sum(axis=1, keepdims=True)

    # pi P = pi says the same as pi (P - I) = 0, the equation of a CTMC.
    return solve_CTMC(P - np.eye(P.shape[0]))


def sum_matrix_list(mat_list: Sequence[ArrayLike]) -> NDArray[np.float64]:
    """Sum transition-rate matrices without mutating the caller's matrices."""
    # NumPy accepts a sequence of matrices here, though its stub omits that form.
    return np.sum(cast(Any, mat_list), axis=0)


def check_BMAP_representation(
    D_list: Sequence[ArrayLike],
    prec: float = PRECISION_VALUE,
) -> bool:
    """Check rate signs, row balance, and eventual arrival from every phase.

    D0 describes transitions without arrivals; Dk describes a batch of k.
    D0 must be transient, so a closed silent class cannot trap the sampler.
    These conditions follow BuTools' CheckMAPRepresentation/check.py.

    A "closed silent class" is a set of phases that silent jumps never leave and
    that has no arrivals. `prec` is the tolerance for the row sums.
    """
    # There must be D0 and at least D1, all square and of one size.
    if len(D_list) < 2:
        return False
    try:
        matrices = [_square_matrix(matrix) for matrix in D_list]
    except ValueError:
        return False
    D0 = matrices[0]
    if any(matrix.shape != D0.shape for matrix in matrices[1:]):
        return False

    # Signs: D0 has a negative diagonal, and every other rate is nonnegative.
    if np.any(np.diag(D0) >= 0):
        return False
    if np.any(D0 - np.diag(np.diag(D0)) < 0):
        return False
    if any(np.any(matrix < 0) for matrix in matrices[1:]):
        return False

    # Balance: the diagonal of D0 offsets all the rates out of its phase.
    if np.any(abs(sum_matrix_list(matrices).sum(axis=1)) > prec):
        return False

    # Every phase must reach an arrival along silent transitions. This finite
    # graph check detects closed silent classes without a near-zero eigenvalue
    # being mistaken for a strictly negative one due to floating-point rounding.
    silent = D0 - np.diag(np.diag(D0))
    can_arrive = np.any(np.hstack(matrices[1:]) > 0, axis=1)

    # Each round adds the phases one silent jump away from those found so far.
    for _ in range(D0.shape[0]):
        can_arrive |= np.any((silent > 0) & can_arrive[None, :], axis=1)

    return bool(np.all(can_arrive))


def BMAP_generator(
    D_list: Sequence[ArrayLike],
    initial: int | None = None,
) -> Iterator[float | list[float]]:
    """Yield MAP intervals in seconds, or BMAP [interval, batch_size] pairs.

    Rates in D0...DN are per second. With no initial phase, start in the
    stationary distribution of the sampled phase process at a time origin.
    This first interval is therefore a stationary-time residual; subsequent
    intervals start at arrivals. It is not an arrival-stationary initial sample.
    Each step waits an exponential phase holding time and selects a silent
    transition or a batch. See BuTools' SamplesFromMMAP in map/misc.py.

    In other words, the first interval is what remains of a gap that is already
    under way at a random moment in the long run.

    Parameters
    ----------
    D_list: sequence of matrices
        D0, D1 and so on, rates per second, one row and column per phase.
    initial: int or None
        the phase to start in, counting from 0. Defaults to None, which draws it
        from the stationary distribution.
    """
    if not check_BMAP_representation(D_list):
        raise ValueError("input is not a valid BMAP representation.")

    matrices = [np.asarray(matrix, dtype=float) for matrix in D_list]
    M = matrices[0].shape[0]  # The number of phases.

    # The mean time in seconds that the chain holds each phase.
    sojourn = -1 / np.diag(matrices[0])

    # For each phase, the probability of every possible next event: a rate
    # divided by the total rate of that phase.
    silent = matrices[0] - np.diag(np.diag(matrices[0]))
    # Columns are [silent next phases, batch-1 phases, batch-2 phases, ...].
    probabilities = np.hstack([silent, *matrices[1:]]) * sojourn[:, None]
    # Normalize rounding allowed by the row-balance tolerance; end exactly at 1.
    probabilities /= probabilities.sum(axis=1, keepdims=True)

    # Choose the starting phase.
    if initial is None:
        # Sum silent/marked choices for each destination and multiply by the
        # holding rate. Self-events consume time but do not change the phase;
        # remove them before balancing the phase generator's diagonal. This
        # matches the normalized sampler even when input rows need rounding.
        generator = probabilities.reshape(M, -1, M).sum(axis=1) / sojourn[:, None]
        np.fill_diagonal(generator, 0)
        np.fill_diagonal(generator, -generator.sum(axis=1))

        # Draw from the distribution: a uniform number picks the phase in whose
        # share of the running sum it falls.
        cumulative = np.cumsum(solve_CTMC(generator))
        cumulative[-1] = 1
        state = int(np.searchsorted(cumulative, rand(), side="right"))
    else:
        if not isinstance(initial, (int, np.integer)) or not 0 <= initial < M:
            raise ValueError("initial state must index a BMAP phase.")
        state = initial

    # Running sums per row, for the same kind of draw at every step.
    cumulative = np.cumsum(probabilities, axis=1)
    cumulative[:, -1] = 1

    while True:
        # One interval: follow silent jumps, adding up the time, until an event
        # with a packet. A column number below M stands for a silent jump.
        interval = 0
        while state < M:
            # rand() can return zero. Clip that endpoint before taking log so
            # an otherwise finite exponential holding time cannot become inf.
            draw = max(rand(), np.nextafter(0.0, 1.0))

            # -log(uniform) times the mean is an exponential time.
            interval -= np.log(draw) * sojourn[state]
            state = int(np.searchsorted(cumulative[state], rand(), side="right"))

        # The column tells both the batch size and the new phase.
        batch = state // M
        state %= M

        # A plain MAP always brings one packet, so only the time is given.
        yield [interval, batch] if len(matrices) > 2 else interval
