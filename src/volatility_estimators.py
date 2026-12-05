"""Volatility and regime estimators over price series (stdlib only, no I/O).

Analysis helpers: they describe the market, they do not decide, size or veto
an order. Inputs are plain sequences; every estimator returns ``None`` when the
series is too short, non-positive or non-finite, so callers must treat a
missing value as "unknown" and fail closed (``HOLD``), never as zero risk.

References: J.P. Morgan RiskMetrics (EWMA), Parkinson (1980), Garman and Klass
(1980), Hurst (1951) rescaled-range analysis, Lo and MacKinlay (1988) variance
ratio.
"""
from __future__ import annotations

import math
from collections.abc import Sequence
from itertools import pairwise

__all__ = [
    "classify_regime",
    "ewma_volatility",
    "garman_klass_volatility",
    "hurst_exponent",
    "log_returns",
    "parkinson_volatility",
    "variance_ratio",
    "volatility_target_scale",
]


def log_returns(prices: Sequence[float]) -> list[float] | None:
    """Log returns, or ``None`` when any price is non-positive or non-finite."""
    if len(prices) < 2:
        return None
    for price in prices:
        if not math.isfinite(price) or price <= 0.0:
            return None
    return [math.log(b / a) for a, b in pairwise(prices)]


def ewma_volatility(prices: Sequence[float], decay: float = 0.94) -> float | None:
    """RiskMetrics EWMA volatility per bar (standard deviation of log returns).

    Reacts faster to a volatility burst than a flat window of the same length.
    Seeded with the mean square of the first ``min(10, n)`` returns.
    """
    if not 0.0 < decay < 1.0:
        raise ValueError("decay must be in (0, 1)")
    returns = log_returns(prices)
    if returns is None:
        return None
    seed_len = min(10, len(returns))
    variance = math.fsum(r * r for r in returns[:seed_len]) / seed_len
    for r in returns[seed_len:]:
        variance = decay * variance + (1.0 - decay) * r * r
    return math.sqrt(variance)


def _valid_bar(high: float, low: float) -> bool:
    return math.isfinite(high) and math.isfinite(low) and 0.0 < low <= high


def parkinson_volatility(highs: Sequence[float], lows: Sequence[float]) -> float | None:
    """High-low range volatility per bar; about 5x more efficient than close-to-close."""
    if len(highs) != len(lows) or not highs:
        return None
    total = 0.0
    for high, low in zip(highs, lows, strict=True):
        if not _valid_bar(high, low):
            return None
        total += math.log(high / low) ** 2
    return math.sqrt(total / (4.0 * math.log(2.0) * len(highs)))


def garman_klass_volatility(
    opens: Sequence[float],
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
) -> float | None:
    """Garman-Klass OHLC volatility per bar; ``None`` on any malformed candle."""
    n = len(opens)
    if n == 0 or not (len(highs) == len(lows) == len(closes) == n):
        return None
    total = 0.0
    for o, h, low, c in zip(opens, highs, lows, closes, strict=True):
        if not _valid_bar(h, low) or not all(math.isfinite(v) and v > 0.0 for v in (o, c)):
            return None
        total += 0.5 * math.log(h / low) ** 2 - (2.0 * math.log(2.0) - 1.0) * math.log(c / o) ** 2
    # Rounding can push a near-flat window a hair below zero.
    return math.sqrt(max(0.0, total / n))


def hurst_exponent(prices: Sequence[float], min_window: int = 8) -> float | None:
    """Rescaled-range Hurst exponent of log returns.

    About 0.5 is a random walk, above it trends persist, below it moves tend to
    revert. Needs at least ``4 * min_window`` returns; ``None`` for a flat series.
    Rescaled-range is biased upward on short samples (a random walk of ~1000
    bars reads about 0.6), so compare against that, not against 0.5.
    """
    if min_window < 4:
        raise ValueError("min_window must be at least 4")
    returns = log_returns(prices)
    if returns is None or len(returns) < 4 * min_window:
        return None
    sizes: list[int] = []
    size = min_window
    while size <= len(returns) // 2:
        sizes.append(size)
        size *= 2
    points: list[tuple[float, float]] = []
    for size in sizes:
        rs_values = []
        for start in range(0, len(returns) - size + 1, size):
            rs = _rescaled_range(returns[start : start + size])
            if rs is not None:
                rs_values.append(rs)
        if rs_values:
            points.append((math.log(size), math.log(math.fsum(rs_values) / len(rs_values))))
    if len(points) < 2:
        return None
    mean_x = math.fsum(x for x, _ in points) / len(points)
    mean_y = math.fsum(y for _, y in points) / len(points)
    denom = math.fsum((x - mean_x) ** 2 for x, _ in points)
    if denom <= 0.0:
        return None
    return math.fsum((x - mean_x) * (y - mean_y) for x, y in points) / denom


def _rescaled_range(window: Sequence[float]) -> float | None:
    mean = math.fsum(window) / len(window)
    std = math.sqrt(math.fsum((r - mean) ** 2 for r in window) / len(window))
    if std <= 1e-15:
        return None
    cumulative = 0.0
    low = high = 0.0
    for r in window:
        cumulative += r - mean
        low = min(low, cumulative)
        high = max(high, cumulative)
    return (high - low) / std


def variance_ratio(prices: Sequence[float], lag: int = 4) -> float | None:
    """Lo-MacKinlay variance ratio ``Var(lag-bar return) / (lag * Var(1-bar return))``.

    Above 1 suggests momentum, below 1 mean reversion, 1 is a random walk.
    """
    if lag < 2:
        raise ValueError("lag must be at least 2")
    returns = log_returns(prices)
    if returns is None or len(returns) < lag * 4:
        return None
    mean = math.fsum(returns) / len(returns)
    var_1 = math.fsum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
    if var_1 <= 1e-18:
        return None
    window_sums = [math.fsum(returns[i : i + lag]) for i in range(len(returns) - lag + 1)]
    var_q = math.fsum((s - lag * mean) ** 2 for s in window_sums) / (len(window_sums) - 1)
    return var_q / (lag * var_1)


def classify_regime(
    prices: Sequence[float],
    *,
    trend_hurst: float = 0.65,
    revert_hurst: float = 0.50,
    lag: int = 4,
) -> str:
    """Label the series ``trending``, ``mean_reverting``, ``random_walk`` or ``unknown``.

    Both the Hurst exponent and the variance ratio must agree; any
    disagreement or missing statistic yields ``random_walk`` so no strategy
    gets an edge the data does not support, and ``unknown`` when data is short.
    """
    hurst = hurst_exponent(prices)
    ratio = variance_ratio(prices, lag)
    if hurst is None or ratio is None:
        return "unknown"
    if hurst >= trend_hurst and ratio > 1.0:
        return "trending"
    if hurst <= revert_hurst and ratio < 1.0:
        return "mean_reverting"
    return "random_walk"


def volatility_target_scale(
    realized_volatility: float | None,
    target_volatility: float,
    *,
    max_scale: float = 1.0,
) -> float:
    """Size multiplier that steers realised volatility towards the target.

    Capped at ``max_scale`` (default 1.0) so it can only shrink a position, and
    ``0.0`` when the realised volatility is unknown or invalid.
    """
    if target_volatility <= 0.0 or max_scale <= 0.0:
        raise ValueError("target_volatility and max_scale must be positive")
    if realized_volatility is None or not math.isfinite(realized_volatility) or realized_volatility <= 0.0:
        return 0.0
    return min(max_scale, target_volatility / realized_volatility)
