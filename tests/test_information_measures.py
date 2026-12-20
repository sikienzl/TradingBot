"""Tests for the discrete entropy measures."""

import math

import pytest

from src.information_measures import binned_entropy, shannon_entropy, sign_entropy


def test_shannon_entropy_matches_closed_forms():
    assert shannon_entropy(["a"] * 10) == pytest.approx(0.0)
    assert shannon_entropy(["a", "b"]) == pytest.approx(1.0)
    assert shannon_entropy(["a", "b", "c", "d"]) == pytest.approx(2.0)
    half = 0.5 * math.log2(2.0)
    assert shannon_entropy(["a"] * 5 + ["b"] * 5) == pytest.approx(half * 2)
    assert shannon_entropy([]) is None


def test_shannon_entropy_of_biased_coin_is_below_one_bit():
    assert shannon_entropy(["up"] * 9 + ["down"]) < 1.0


def test_binned_entropy_is_normalised_and_rejects_degenerate_input():
    values = list(range(100))
    assert binned_entropy(values, bins=4) == pytest.approx(1.0)
    assert binned_entropy([1.0] * 20) is None
    assert binned_entropy([float("nan"), float("inf")]) is None
    assert binned_entropy([]) is None
    with pytest.raises(ValueError, match="bins"):
        binned_entropy([1.0, 2.0], bins=1)


def test_binned_entropy_ignores_non_finite_values():
    with_noise = [1.0, 2.0, 3.0, 4.0, float("nan"), float("inf")]
    assert binned_entropy(with_noise, bins=4) == pytest.approx(binned_entropy([1.0, 2.0, 3.0, 4.0], bins=4))


def test_binned_entropy_is_lower_for_a_piled_up_distribution():
    spread = list(range(50)) + list(range(50))
    piled = [0.0] * 90 + [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0]
    assert binned_entropy(piled, bins=8) < binned_entropy(spread, bins=8)


def test_sign_entropy_counts_only_directional_moves():
    assert sign_entropy([100.0, 101.0, 100.0, 101.0, 100.0]) == pytest.approx(1.0)
    assert sign_entropy([100.0, 101.0, 102.0, 103.0]) == pytest.approx(0.0)
    # Three directional moves, so the same value with or without flat repeats.
    assert sign_entropy([100.0, 101.0, 101.0, 100.0, 100.0, 101.0]) == pytest.approx(
        sign_entropy([100.0, 101.0, 100.0, 101.0])
    )
    assert sign_entropy([100.0, 101.0]) is None
    assert sign_entropy([100.0, 100.0, 100.0]) is None


def test_sign_entropy_fails_closed_on_bad_prices():
    assert sign_entropy([100.0, 0.0, 101.0]) is None
    assert sign_entropy([100.0, -1.0, 101.0]) is None
    assert sign_entropy([100.0, float("nan"), 101.0]) is None
    assert sign_entropy([float("inf"), 100.0, 101.0]) is None
