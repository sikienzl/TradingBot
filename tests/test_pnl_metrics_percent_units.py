"""Journal ``pnl_pct`` is written in percent units, including magnitudes below 1."""

import pytest

from src.pnl_metrics import extract_return_pct


@pytest.mark.parametrize("key", ["pnl_pct", "pnl_percent", "return_pct"])
@pytest.mark.parametrize(
    ("raw", "expected"),
    [("0.158", 0.00158), ("1.0", 0.01), ("-0.227", -0.00227), ("5", 0.05)],
)
def test_percent_named_columns_are_always_percent(key, raw, expected):
    assert extract_return_pct({key: raw}) == pytest.approx(expected)


def test_bare_return_column_keeps_magnitude_heuristic():
    assert extract_return_pct({"return": "0.05"}) == pytest.approx(0.05)
    assert extract_return_pct({"return": "5"}) == pytest.approx(0.05)
