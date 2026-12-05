"""Tests for the volatility and regime estimators."""

import math
import random

import pytest

from src.volatility_estimators import (
    classify_regime,
    ewma_volatility,
    garman_klass_volatility,
    hurst_exponent,
    log_returns,
    parkinson_volatility,
    variance_ratio,
    volatility_target_scale,
)


def _prices_from_returns(returns, start=100.0):
    prices = [start]
    for r in returns:
        prices.append(prices[-1] * math.exp(r))
    return prices


def _ar1(n, phi, seed=11, sigma=0.01):
    rng = random.Random(seed)
    out, prev = [], 0.0
    for _ in range(n):
        prev = phi * prev + rng.gauss(0.0, sigma)
        out.append(prev)
    return _prices_from_returns(out)


def test_log_returns_rejects_bad_prices():
    assert log_returns([100.0, 110.0]) == pytest.approx([math.log(1.1)])
    assert log_returns([100.0]) is None
    assert log_returns([100.0, 0.0]) is None
    assert log_returns([100.0, -1.0]) is None
    assert log_returns([100.0, float("nan")]) is None


def test_ewma_equals_constant_return_magnitude():
    assert ewma_volatility(_prices_from_returns([0.01] * 60)) == pytest.approx(0.01)
    assert ewma_volatility([1.0]) is None
    with pytest.raises(ValueError, match="decay"):
        ewma_volatility([1.0, 2.0], decay=1.0)


def test_ewma_reacts_to_a_recent_burst_faster_than_the_flat_window():
    calm = [0.001, -0.001] * 40
    burst = calm + [0.03, -0.03, 0.03, -0.03]
    prices = _prices_from_returns(burst)
    ewma = ewma_volatility(prices)
    returns = log_returns(prices)
    flat = math.sqrt(sum(r * r for r in returns) / len(returns))
    assert ewma is not None
    assert ewma > flat


def test_parkinson_matches_closed_form_and_rejects_bad_bars():
    x = 0.02
    highs = [100.0 * math.exp(x)] * 5
    lows = [100.0] * 5
    assert parkinson_volatility(highs, lows) == pytest.approx(x / (2.0 * math.sqrt(math.log(2.0))))
    assert parkinson_volatility([], []) is None
    assert parkinson_volatility([100.0], [101.0]) is None
    assert parkinson_volatility([100.0, 101.0], [99.0]) is None
    assert parkinson_volatility([100.0], [0.0]) is None


def test_garman_klass_matches_closed_form_for_flat_open_close():
    x = 0.02
    highs = [100.0 * math.exp(x)] * 4
    lows = [100.0] * 4
    flat = [100.0] * 4
    assert garman_klass_volatility(flat, highs, lows, flat) == pytest.approx(
        math.sqrt(0.5) * x
    )
    assert garman_klass_volatility([], [], [], []) is None
    assert garman_klass_volatility([100.0], [101.0], [99.0], [0.0]) is None
    assert garman_klass_volatility([100.0], [99.0], [101.0], [100.0]) is None


def test_variance_ratio_separates_momentum_from_reversion():
    trending = variance_ratio(_ar1(600, 0.5))
    reverting = variance_ratio(_ar1(600, -0.5))
    assert trending is not None and reverting is not None
    assert trending > 1.0 > reverting
    assert variance_ratio(_prices_from_returns([0.0] * 100)) is None
    assert variance_ratio([1.0, 2.0, 3.0]) is None
    with pytest.raises(ValueError, match="lag"):
        variance_ratio([1.0] * 50, lag=1)


def test_hurst_orders_persistent_above_antipersistent():
    persistent = hurst_exponent(_ar1(1024, 0.6))
    anti = hurst_exponent(_ar1(1024, -0.6))
    assert persistent is not None and anti is not None
    assert persistent > anti + 0.1
    assert hurst_exponent(_prices_from_returns([0.01] * 200)) is None
    assert hurst_exponent([100.0] * 10) is None
    with pytest.raises(ValueError, match="min_window"):
        hurst_exponent([1.0] * 50, min_window=3)


def test_classify_regime():
    assert classify_regime([100.0, 101.0]) == "unknown"
    assert classify_regime(_ar1(1024, 0.6)) == "trending"
    assert classify_regime(_ar1(1024, -0.8)) == "mean_reverting"
    assert classify_regime(_ar1(1024, 0.0)) == "random_walk"


def test_classify_regime_demands_agreement_between_both_statistics():
    series = _ar1(1024, 0.6)
    assert classify_regime(series, trend_hurst=2.0, revert_hurst=-1.0) == "random_walk"


def test_volatility_target_scale_only_shrinks_and_fails_closed():
    assert volatility_target_scale(0.04, 0.02) == pytest.approx(0.5)
    assert volatility_target_scale(0.01, 0.02) == 1.0
    assert volatility_target_scale(0.01, 0.02, max_scale=3.0) == pytest.approx(2.0)
    assert volatility_target_scale(None, 0.02) == 0.0
    assert volatility_target_scale(0.0, 0.02) == 0.0
    assert volatility_target_scale(float("nan"), 0.02) == 0.0
    with pytest.raises(ValueError, match="target_volatility"):
        volatility_target_scale(0.01, 0.0)
