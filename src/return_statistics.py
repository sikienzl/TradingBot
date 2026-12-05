"""Small-sample statistics for per-trade returns (stdlib only, no I/O).

These helpers judge whether a short trade history is evidence of an edge or
noise. They are analysis tools: nothing here places, sizes or vetoes an order,
so they can never loosen a risk guardrail. Every resampling routine takes an
explicit ``seed`` and is fully reproducible. Returns are decimal fractions
(``0.01`` is 1 %). Non-finite inputs are dropped, and every estimator that
cannot produce a defensible number returns ``None`` or ``0.0`` instead of
guessing.

References: Bailey and Lopez de Prado, "The Sharpe Ratio Efficient Frontier"
(Probabilistic Sharpe Ratio, minimum track record length); Politis and Romano
(circular block bootstrap); Wilson (1927) score interval; Kelly (1956).
"""
from __future__ import annotations

import math
import random
from collections.abc import Callable, Iterable, Sequence
from statistics import NormalDist
from typing import Any

__all__ = [
    "block_bootstrap_ci",
    "empirical_kelly_fraction",
    "minimum_track_record_length",
    "monte_carlo_drawdown",
    "probabilistic_sharpe_ratio",
    "sharpe_per_trade",
    "sortino_per_trade",
    "summarize_trade_returns",
    "wilson_interval",
]

_NORMAL = NormalDist()
MIN_KELLY_SAMPLES = 30


def _finite(values: Iterable[float]) -> list[float]:
    out: list[float] = []
    for value in values:
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            out.append(number)
    return out


def _mean(values: Sequence[float]) -> float:
    return math.fsum(values) / len(values)


def _sample_std(values: Sequence[float]) -> float:
    mean = _mean(values)
    return math.sqrt(math.fsum((v - mean) ** 2 for v in values) / (len(values) - 1))


def _is_flat(std: float, mean: float) -> bool:
    # A constant series leaves ~1e-17 of rounding noise that would explode a ratio.
    return std <= 1e-12 * max(abs(mean), 1e-12)


def sharpe_per_trade(returns: Iterable[float]) -> float:
    """Mean over sample standard deviation of per-trade returns (not annualised).

    ``0.0`` for fewer than two usable returns or zero variance.
    """
    samples = _finite(returns)
    if len(samples) < 2:
        return 0.0
    std = _sample_std(samples)
    mean = _mean(samples)
    if _is_flat(std, mean):
        return 0.0
    return mean / std


def sortino_per_trade(returns: Iterable[float], target: float = 0.0) -> float:
    """Excess mean over downside deviation; ``0.0`` when there is no downside."""
    samples = _finite(returns)
    if len(samples) < 2:
        return 0.0
    downside = math.sqrt(math.fsum(min(v - target, 0.0) ** 2 for v in samples) / len(samples))
    if downside <= 0.0:
        return 0.0
    return (_mean(samples) - target) / downside


def _shape(samples: Sequence[float]) -> tuple[float, float, float, float]:
    """Return ``(sharpe, skewness, kurtosis, n)`` with population moments."""
    n = len(samples)
    mean = _mean(samples)
    m2 = math.fsum((v - mean) ** 2 for v in samples) / n
    std = math.sqrt(m2)
    if _is_flat(std, mean):
        return 0.0, 0.0, 3.0, float(n)
    m3 = math.fsum((v - mean) ** 3 for v in samples) / n
    m4 = math.fsum((v - mean) ** 4 for v in samples) / n
    return mean / std, m3 / std**3, m4 / std**4, float(n)


def _sharpe_variance_term(sharpe: float, skew: float, kurt: float) -> float:
    return 1.0 - skew * sharpe + (kurt - 1.0) / 4.0 * sharpe**2


def probabilistic_sharpe_ratio(
    returns: Iterable[float], benchmark_sharpe: float = 0.0
) -> float:
    """Probability that the true per-trade Sharpe exceeds ``benchmark_sharpe``.

    Corrects for sample size, skewness and fat tails. ``0.0`` (no evidence)
    when there are fewer than three returns or the estimator is undefined.
    """
    samples = _finite(returns)
    if len(samples) < 3:
        return 0.0
    sharpe, skew, kurt, n = _shape(samples)
    term = _sharpe_variance_term(sharpe, skew, kurt)
    if term <= 0.0:
        return 0.0
    z = (sharpe - benchmark_sharpe) * math.sqrt(n - 1.0) / math.sqrt(term)
    return _NORMAL.cdf(z)


def minimum_track_record_length(
    returns: Iterable[float],
    benchmark_sharpe: float = 0.0,
    confidence: float = 0.95,
) -> int | None:
    """Trades needed before the observed Sharpe beats the benchmark at ``confidence``.

    ``None`` when the observed Sharpe does not exceed the benchmark, because
    no amount of data would then support the claim.
    """
    if not 0.5 < confidence < 1.0:
        raise ValueError("confidence must be in (0.5, 1)")
    samples = _finite(returns)
    if len(samples) < 3:
        return None
    sharpe, skew, kurt, _ = _shape(samples)
    term = _sharpe_variance_term(sharpe, skew, kurt)
    if sharpe <= benchmark_sharpe or term <= 0.0:
        return None
    z = _NORMAL.inv_cdf(confidence)
    return math.ceil(1.0 + term * (z / (sharpe - benchmark_sharpe)) ** 2)


def wilson_interval(wins: int, trials: int, confidence: float = 0.95) -> tuple[float, float]:
    """Wilson score interval for a win rate; ``(0.0, 1.0)`` with no trials."""
    if not 0.0 < confidence < 1.0:
        raise ValueError("confidence must be in (0, 1)")
    if trials <= 0:
        return 0.0, 1.0
    wins = min(max(wins, 0), trials)
    z = _NORMAL.inv_cdf(0.5 + confidence / 2.0)
    phat = wins / trials
    denom = 1.0 + z * z / trials
    centre = (phat + z * z / (2.0 * trials)) / denom
    half = z * math.sqrt(phat * (1.0 - phat) / trials + z * z / (4.0 * trials**2)) / denom
    low = 0.0 if wins == 0 else max(0.0, centre - half)
    high = 1.0 if wins == trials else min(1.0, centre + half)
    return low, high


def _default_block_size(n: int) -> int:
    return max(1, round(n ** (1.0 / 3.0)))


def _resample_blocks(samples: Sequence[float], block_size: int, rng: random.Random) -> list[float]:
    n = len(samples)
    out: list[float] = []
    while len(out) < n:
        start = rng.randrange(n)
        out.extend(samples[(start + i) % n] for i in range(block_size))
    return out[:n]


def block_bootstrap_ci(
    values: Iterable[float],
    statistic: Callable[[Sequence[float]], float],
    *,
    n_resamples: int = 2000,
    confidence: float = 0.95,
    block_size: int | None = None,
    seed: int = 0,
) -> tuple[float, float] | None:
    """Percentile confidence interval of ``statistic`` via a circular block bootstrap.

    Blocks keep short-range autocorrelation (trades that follow each other
    share a regime), which an i.i.d. bootstrap would understate. ``None`` for
    fewer than two usable values.
    """
    if n_resamples < 1:
        raise ValueError("n_resamples must be at least 1")
    if not 0.0 < confidence < 1.0:
        raise ValueError("confidence must be in (0, 1)")
    samples = _finite(values)
    if len(samples) < 2:
        return None
    size = block_size if block_size is not None else _default_block_size(len(samples))
    if size < 1:
        raise ValueError("block_size must be at least 1")
    rng = random.Random(seed)
    stats = sorted(
        statistic(_resample_blocks(samples, size, rng)) for _ in range(n_resamples)
    )
    alpha = (1.0 - confidence) / 2.0
    low = stats[min(len(stats) - 1, int(alpha * len(stats)))]
    high = stats[min(len(stats) - 1, int((1.0 - alpha) * len(stats)))]
    return low, high


def _max_drawdown(path: Sequence[float]) -> float:
    peak = path[0]
    worst = 0.0
    for equity in path:
        peak = max(peak, equity)
        worst = max(worst, (peak - equity) / peak if peak > 0 else 1.0)
    return worst


def monte_carlo_drawdown(
    returns: Iterable[float],
    *,
    position_fraction: float = 1.0,
    n_paths: int = 2000,
    horizon: int | None = None,
    ruin_drawdown: float = 0.5,
    block_size: int | None = None,
    seed: int = 0,
) -> dict[str, float] | None:
    """Distribution of the maximum drawdown when the observed trades reorder.

    Each path compounds ``horizon`` resampled trades, risking
    ``position_fraction`` of equity per trade. The realised drawdown is one
    draw from this distribution; the 95th and 99th percentiles show what a
    worse ordering of the same trades would have cost. ``None`` for fewer than
    two usable returns.
    """
    if n_paths < 1:
        raise ValueError("n_paths must be at least 1")
    if not 0.0 < position_fraction <= 1.0:
        raise ValueError("position_fraction must be in (0, 1]")
    if not 0.0 < ruin_drawdown <= 1.0:
        raise ValueError("ruin_drawdown must be in (0, 1]")
    samples = _finite(returns)
    if len(samples) < 2:
        return None
    steps = horizon if horizon is not None else len(samples)
    if steps < 1:
        raise ValueError("horizon must be at least 1")
    size = block_size if block_size is not None else _default_block_size(len(samples))
    rng = random.Random(seed)
    drawdowns: list[float] = []
    finals: list[float] = []
    for _ in range(n_paths):
        equity = 1.0
        path = [equity]
        drawn: list[float] = []
        while len(drawn) < steps:
            drawn.extend(_resample_blocks(samples, size, rng))
        for r in drawn[:steps]:
            equity *= max(0.0, 1.0 + position_fraction * r)
            path.append(equity)
        drawdowns.append(_max_drawdown(path))
        finals.append(equity)
    drawdowns.sort()
    finals.sort()

    def pct(data: list[float], q: float) -> float:
        return data[min(len(data) - 1, int(q * len(data)))]

    return {
        "drawdown_p50": pct(drawdowns, 0.50),
        "drawdown_p95": pct(drawdowns, 0.95),
        "drawdown_p99": pct(drawdowns, 0.99),
        "ruin_probability": sum(1 for d in drawdowns if d >= ruin_drawdown) / n_paths,
        "final_equity_p05": pct(finals, 0.05),
        "final_equity_p50": pct(finals, 0.50),
        "loss_probability": sum(1 for f in finals if f < 1.0) / n_paths,
    }


def empirical_kelly_fraction(
    returns: Iterable[float],
    *,
    fraction: float = 0.25,
    max_fraction: float = 0.25,
) -> float:
    """Conservative growth-optimal stake as a share of equity, ``0.0`` without an edge.

    Maximises the mean log growth of ``1 + f * r`` over the sample, shrinks the
    result by ``1 - 1 / t**2`` (the t-statistic of the mean) to account for
    estimation error, then scales by ``fraction`` and caps at ``max_fraction``.
    Fewer than ``MIN_KELLY_SAMPLES`` returns or a non-positive mean give
    ``0.0``. The result is a ceiling suggestion: it may lower a position size
    but must never be used to raise a configured limit.
    """
    if not 0.0 < fraction <= 1.0 or not 0.0 < max_fraction <= 1.0:
        raise ValueError("fraction and max_fraction must be in (0, 1]")
    samples = _finite(returns)
    if len(samples) < MIN_KELLY_SAMPLES:
        return 0.0
    mean = _mean(samples)
    std = _sample_std(samples)
    if mean <= 0.0 or _is_flat(std, mean):
        return 0.0
    t_stat = mean / (std / math.sqrt(len(samples)))
    shrink = max(0.0, 1.0 - 1.0 / (t_stat * t_stat))
    if shrink <= 0.0:
        return 0.0
    worst = min(samples)
    upper = 1.0 if worst >= 0.0 else min(1.0, 0.999 / -worst)

    def growth(f: float) -> float:
        return math.fsum(math.log1p(f * r) for r in samples) / len(samples)

    low, high = 0.0, upper
    for _ in range(80):  # growth() is concave in f, so a ternary search converges
        left = low + (high - low) / 3.0
        right = high - (high - low) / 3.0
        if growth(left) < growth(right):
            low = left
        else:
            high = right
    optimum = (low + high) / 2.0
    return min(max_fraction, max(0.0, fraction * shrink * optimum))


def summarize_trade_returns(
    returns: Iterable[float],
    *,
    round_trip_cost: float = 0.0,
    benchmark_sharpe: float = 0.0,
    n_resamples: int = 2000,
    seed: int = 0,
) -> dict[str, Any]:
    """One report with point estimates, intervals and a verdict flag.

    ``round_trip_cost`` (decimal, e.g. ``0.006``) is subtracted from every
    return first, so a gross dry-run journal can be judged net of fees and
    slippage. ``edge_supported`` is true only when the lower bootstrap bound of
    the mean is positive *and* the Probabilistic Sharpe Ratio reaches 0.95.
    """
    if round_trip_cost < 0.0:
        raise ValueError("round_trip_cost must be non-negative")
    samples = [r - round_trip_cost for r in _finite(returns)]
    n = len(samples)
    report: dict[str, Any] = {"trades": n, "round_trip_cost": round_trip_cost}
    if n < 2:
        report["edge_supported"] = False
        return report
    wins = sum(1 for r in samples if r > 0.0)
    mean_ci = block_bootstrap_ci(
        samples, _mean, n_resamples=n_resamples, seed=seed
    )
    psr = probabilistic_sharpe_ratio(samples, benchmark_sharpe)
    report.update(
        {
            "mean_return": _mean(samples),
            "mean_return_ci95": mean_ci,
            "win_rate": wins / n,
            "win_rate_ci95": wilson_interval(wins, n),
            "sharpe_per_trade": sharpe_per_trade(samples),
            "sortino_per_trade": sortino_per_trade(samples),
            "probabilistic_sharpe_ratio": psr,
            "min_track_record_length": minimum_track_record_length(
                samples, benchmark_sharpe
            ),
            "kelly_fraction": empirical_kelly_fraction(samples),
            "monte_carlo": monte_carlo_drawdown(
                samples, n_paths=max(100, n_resamples // 2), seed=seed
            ),
        }
    )
    report["edge_supported"] = bool(mean_ci is not None and mean_ci[0] > 0.0 and psr >= 0.95)
    return report
