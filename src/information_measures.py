"""Discrete entropy measures over price or return series (stdlib only, no I/O).

Analysis helpers: they describe how spread out or how one-sided a series is,
they do not decide, size or veto an order. Every measure returns ``None`` when
the input is empty, degenerate or non-finite, so callers must treat a missing
value as "unknown" and never as "no information" or "no risk".

References: Shannon (1948). Normalised entropy divides by the maximum
``log2(k)`` for ``k`` outcomes, which keeps windows of different spread and
different bin counts comparable.
"""
from __future__ import annotations

import math
from collections import Counter
from collections.abc import Hashable, Sequence
from itertools import pairwise

__all__ = ["binned_entropy", "shannon_entropy", "sign_entropy"]


def shannon_entropy(values: Sequence[Hashable]) -> float | None:
    """Entropy in bits of the empirical distribution of ``values``.

    ``0.0`` means every observation is identical; a uniform distribution over
    ``k`` outcomes reaches ``log2(k)``. ``None`` for an empty series.
    """
    total_observations = len(values)
    if total_observations == 0:
        return None
    entropy = 0.0
    for count in Counter(values).values():
        probability = count / total_observations
        entropy -= probability * math.log2(probability)
    return entropy


def binned_entropy(values: Sequence[float], bins: int = 10) -> float | None:
    """Normalised entropy in ``[0, 1]`` of equal-width bins over finite values.

    Dividing by ``log2(bins)`` makes windows with a different spread directly
    comparable. ``None`` when no finite value exists or when all values are
    identical, because a degenerate range cannot be binned meaningfully.
    """
    if bins < 2:
        raise ValueError("bins must be at least 2")
    finite = [float(value) for value in values if math.isfinite(float(value))]
    if not finite:
        return None
    low = min(finite)
    high = max(finite)
    if high <= low:
        return None

    span = high - low
    counts = [0] * bins
    for value in finite:
        index = int((value - low) / span * bins)
        counts[min(index, bins - 1)] += 1

    entropy = 0.0
    for count in counts:
        if count:
            probability = count / len(finite)
            entropy -= probability * math.log2(probability)
    return entropy / math.log2(bins)


def sign_entropy(prices: Sequence[float]) -> float | None:
    """Entropy in bits of the up/down sequence of consecutive prices.

    ``1.0`` is a balanced mix of up and down moves, ``0.0`` means every move
    had the same direction. Flat moves are ignored; ``None`` when any price is
    non-positive or non-finite, or when fewer than two directional moves exist.
    """
    if len(prices) < 3:
        return None
    signs: list[int] = []
    for previous, current in pairwise(prices):
        if not (math.isfinite(previous) and math.isfinite(current)):
            return None
        if previous <= 0.0 or current <= 0.0:
            return None
        if current > previous:
            signs.append(1)
        elif current < previous:
            signs.append(-1)
    if len(signs) < 2:
        return None
    return shannon_entropy(signs)
