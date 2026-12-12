"""Tests for the per-trade return statistics."""

import math
import random

import pytest

from src.return_statistics import (
    MIN_KELLY_SAMPLES,
    block_bootstrap_ci,
    empirical_kelly_fraction,
    minimum_track_record_length,
    monte_carlo_drawdown,
    probabilistic_sharpe_ratio,
    sharpe_per_trade,
    sortino_per_trade,
    summarize_trade_returns,
    wilson_interval,
)


def _noise(n: int, mean: float, std: float, seed: int = 7) -> list[float]:
    rng = random.Random(seed)
    return [rng.gauss(mean, std) for _ in range(n)]


def test_sharpe_per_trade_matches_hand_value_and_guards_degenerate_input():
    assert sharpe_per_trade([0.0, 0.2]) == pytest.approx(0.1 / math.sqrt(0.02))
    assert sharpe_per_trade([]) == 0.0
    assert sharpe_per_trade([0.1]) == 0.0
    assert sharpe_per_trade([0.1, 0.1, 0.1]) == 0.0


def test_non_finite_values_are_dropped():
    clean = [0.01, -0.02, 0.03]
    dirty = [0.01, float("nan"), -0.02, float("inf"), "x", None, 0.03]
    assert sharpe_per_trade(dirty) == pytest.approx(sharpe_per_trade(clean))


def test_sortino_only_penalises_downside_and_is_zero_without_losses():
    assert sortino_per_trade([0.1, 0.2, 0.3]) == 0.0
    returns = [0.1, -0.1, 0.1, -0.1]
    assert sortino_per_trade(returns) == pytest.approx(0.0)
    assert sortino_per_trade([0.2, 0.2, -0.1, 0.2]) > 0.0


def test_probabilistic_sharpe_ratio_separates_edge_from_noise():
    assert probabilistic_sharpe_ratio(_noise(400, 0.01, 0.02)) > 0.99
    assert probabilistic_sharpe_ratio(_noise(400, -0.01, 0.02)) < 0.01
    assert 0.05 < probabilistic_sharpe_ratio(_noise(60, 0.0, 0.02)) < 0.95
    assert probabilistic_sharpe_ratio([0.1, 0.2]) == 0.0


def test_probabilistic_sharpe_ratio_grows_with_sample_size():
    pattern = [0.02, -0.01, 0.015, -0.005]
    assert probabilistic_sharpe_ratio(pattern * 5) < probabilistic_sharpe_ratio(pattern * 50)


def test_minimum_track_record_length():
    strong = _noise(300, 0.02, 0.02)
    weak = _noise(300, 0.004, 0.02)
    strong_n = minimum_track_record_length(strong)
    weak_n = minimum_track_record_length(weak)
    assert strong_n is not None and weak_n is not None
    assert strong_n < weak_n
    assert minimum_track_record_length(_noise(300, -0.01, 0.02)) is None
    assert minimum_track_record_length([0.1, 0.2]) is None
    with pytest.raises(ValueError, match="confidence"):
        minimum_track_record_length(strong, confidence=0.4)


def test_wilson_interval_known_value_and_edges():
    low, high = wilson_interval(8, 10)
    assert low == pytest.approx(0.4902, abs=1e-3)
    assert high == pytest.approx(0.9433, abs=1e-3)
    assert wilson_interval(0, 0) == (0.0, 1.0)
    assert wilson_interval(0, 20)[0] == 0.0
    assert wilson_interval(20, 20)[1] == 1.0
    assert wilson_interval(99, 10) == wilson_interval(10, 10)
    with pytest.raises(ValueError, match="confidence"):
        wilson_interval(1, 2, confidence=1.0)


def test_block_bootstrap_is_seeded_and_brackets_the_sample_mean():
    data = _noise(120, 0.01, 0.03)
    mean = sum(data) / len(data)

    def stat(values):
        return sum(values) / len(values)

    first = block_bootstrap_ci(data, stat, n_resamples=500, seed=3)
    second = block_bootstrap_ci(data, stat, n_resamples=500, seed=3)
    other = block_bootstrap_ci(data, stat, n_resamples=500, seed=4)
    assert first == second
    assert first != other
    assert first is not None
    assert first[0] < mean < first[1]


def test_block_bootstrap_interval_narrows_with_more_data():
    def stat(values):
        return sum(values) / len(values)

    small = block_bootstrap_ci(_noise(30, 0.0, 0.03), stat, n_resamples=400)
    large = block_bootstrap_ci(_noise(600, 0.0, 0.03), stat, n_resamples=400)
    assert small is not None and large is not None
    assert (large[1] - large[0]) < (small[1] - small[0])


def test_block_bootstrap_validation_and_short_input():
    assert block_bootstrap_ci([0.1], sum) is None
    with pytest.raises(ValueError, match="n_resamples"):
        block_bootstrap_ci([0.1, 0.2], sum, n_resamples=0)
    with pytest.raises(ValueError, match="confidence"):
        block_bootstrap_ci([0.1, 0.2], sum, confidence=1.5)
    with pytest.raises(ValueError, match="block_size"):
        block_bootstrap_ci([0.1, 0.2], sum, block_size=0)


def test_monte_carlo_drawdown_extremes():
    winners = monte_carlo_drawdown([0.01, 0.02, 0.03], n_paths=200)
    assert winners is not None
    assert winners["drawdown_p99"] == 0.0
    assert winners["loss_probability"] == 0.0
    losers = monte_carlo_drawdown([-0.1] * 20, n_paths=200)
    assert losers is not None
    assert losers["ruin_probability"] == 1.0
    assert losers["loss_probability"] == 1.0
    assert losers["drawdown_p50"] == pytest.approx(1 - 0.9**20)


def test_monte_carlo_position_fraction_scales_risk_down():
    data = _noise(100, 0.0, 0.05)
    full = monte_carlo_drawdown(data, position_fraction=1.0, n_paths=300, seed=1)
    quarter = monte_carlo_drawdown(data, position_fraction=0.25, n_paths=300, seed=1)
    assert full is not None and quarter is not None
    assert quarter["drawdown_p95"] < full["drawdown_p95"]


def test_monte_carlo_is_seeded_and_validates_input():
    data = _noise(50, 0.0, 0.02)
    first = monte_carlo_drawdown(data, n_paths=100, seed=9)
    second = monte_carlo_drawdown(data, n_paths=100, seed=9)
    assert first == second
    assert monte_carlo_drawdown([0.1]) is None
    with pytest.raises(ValueError, match="n_paths"):
        monte_carlo_drawdown(data, n_paths=0)
    with pytest.raises(ValueError, match="position_fraction"):
        monte_carlo_drawdown(data, position_fraction=0.0)
    with pytest.raises(ValueError, match="ruin_drawdown"):
        monte_carlo_drawdown(data, ruin_drawdown=0.0)
    with pytest.raises(ValueError, match="horizon"):
        monte_carlo_drawdown(data, horizon=0)


def test_kelly_is_zero_without_a_supported_edge():
    assert empirical_kelly_fraction(_noise(MIN_KELLY_SAMPLES - 1, 0.05, 0.01)) == 0.0
    assert empirical_kelly_fraction(_noise(500, -0.01, 0.02)) == 0.0
    assert empirical_kelly_fraction([0.01] * 100) == 0.0
    assert empirical_kelly_fraction(_noise(40, 0.0005, 0.03)) == 0.0


def test_kelly_is_shrunk_scaled_and_capped():
    coinflip = [0.1] * 60 + [-0.1] * 40
    full = empirical_kelly_fraction(coinflip, fraction=1.0, max_fraction=1.0)
    assert 0.7 < full < 0.8
    assert empirical_kelly_fraction(coinflip, fraction=0.5, max_fraction=1.0) == pytest.approx(
        full / 2.0, rel=1e-6
    )
    assert empirical_kelly_fraction(coinflip, fraction=1.0, max_fraction=0.1) == 0.1
    stronger = [0.1] * 80 + [-0.1] * 20
    assert empirical_kelly_fraction(
        stronger, fraction=1.0, max_fraction=1.0
    ) > full


def test_kelly_never_stakes_into_ruin():
    heavy_tail = [0.05] * 90 + [-0.9] * 5 + [0.05] * 5
    assert 0.0 <= empirical_kelly_fraction(heavy_tail, fraction=1.0, max_fraction=1.0) < 1.0
    with pytest.raises(ValueError, match="fraction"):
        empirical_kelly_fraction([0.1] * 40, fraction=0.0)


def test_summary_supports_a_real_edge_and_rejects_noise():
    edge = summarize_trade_returns(_noise(300, 0.01, 0.02), n_resamples=400)
    assert edge["edge_supported"] is True
    assert edge["mean_return_ci95"][0] > 0.0
    assert edge["monte_carlo"] is not None
    noise = summarize_trade_returns(_noise(300, 0.0, 0.02), n_resamples=400)
    assert noise["edge_supported"] is False


def test_summary_applies_round_trip_cost_before_judging():
    gross = _noise(300, 0.004, 0.003)
    assert summarize_trade_returns(gross, n_resamples=300)["edge_supported"] is True
    net = summarize_trade_returns(gross, round_trip_cost=0.006, n_resamples=300)
    assert net["edge_supported"] is False
    assert net["mean_return"] < 0.0
    assert net["kelly_fraction"] == 0.0


def test_summary_with_too_few_trades_never_claims_an_edge():
    assert summarize_trade_returns([0.5]) == {
        "trades": 1,
        "round_trip_cost": 0.0,
        "edge_supported": False,
    }
    with pytest.raises(ValueError, match="round_trip_cost"):
        summarize_trade_returns([0.1, 0.2], round_trip_cost=-0.1)
