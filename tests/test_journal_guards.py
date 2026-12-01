"""Unit tests for the layer-1 journal guard helpers.

These drive the extracted screening helpers directly, without importing
:mod:`src.trading_bot`, and pin the exact behaviour the two entry guards relied
on before the hotspot split (including the boundary quirks of the threshold
chain).
"""
from __future__ import annotations

import pandas as pd
import pytest

from src.journal_guards import (
    _compute_degraded_entry_sources,
    _compute_dynamic_lossmaker_entry_pairs,
    _lossmaker_reason_column,
    _lossmaker_screening_window,
    _normalize_sell_columns,
    _pair_is_lossmaker,
    _recent_sells_window,
    _source_is_degraded,
    _source_screening_window,
)


def _sell(coin="BTC", source="rules", pnl=-0.12, hold=303.0,
          reason="\u23f0 MAX-HOLD-TIME reached (303s >= 300s)"):
    return {
        "action": "sell",
        "coin": coin,
        "signal_source": source,
        "pnl_base": pnl,
        "hold_seconds": hold,
        "reason": reason,
    }


def _frame(rows):
    return pd.DataFrame(rows)


class TestRecentSellsWindow:
    def test_returns_none_without_sell_rows(self):
        df = _frame([{"action": "buy", "coin": "BTC", "pnl_base": 1.0}])
        assert _recent_sells_window(df, 10) is None

    def test_action_is_matched_case_insensitively_and_untrimmed_never_matches(self):
        df = _frame([
            {"action": "SELL", "coin": "BTC", "pnl_base": -1.0},
            {"action": None, "coin": "ETH", "pnl_base": -1.0},
            {"action": "  Sell ", "coin": "XMR", "pnl_base": -1.0},
        ])
        window = _recent_sells_window(df, 10)
        assert window is not None
        assert list(window["coin"]) == ["BTC"]

    def test_window_below_one_keeps_exactly_the_last_sell(self):
        df = _frame([_sell(pnl=-1.0), _sell(pnl=-2.0), _sell(pnl=-3.0)])
        for window in (0, -3, 1):
            result = _recent_sells_window(df, window)
            assert result is not None
            assert list(result["pnl_base"]) == [-3.0]

    def test_window_larger_than_journal_keeps_every_sell(self):
        df = _frame([_sell(pnl=-1.0), _sell(pnl=-2.0)])
        result = _recent_sells_window(df, 99)
        assert result is not None
        assert len(result) == 2

    def test_result_is_a_copy_of_the_journal(self):
        df = _frame([_sell()])
        result = _recent_sells_window(df, 5)
        assert result is not None
        result["pnl_base"] = 42.0
        assert float(df["pnl_base"].iloc[0]) == -0.12


class TestNormalizeSellColumns:
    def test_missing_signal_source_column_defaults_to_rules(self):
        df = _frame([{"action": "sell", "pnl_base": -1.0}])
        window = df.copy()
        _normalize_sell_columns(window)
        assert list(window["signal_source"]) == ["rules"]

    def test_blank_and_nan_sources_are_lowercased_or_replaced(self):
        df = _frame([
            _sell(source="RULES"),
            _sell(source=None),
            _sell(source=""),
        ])
        window = df.copy()
        _normalize_sell_columns(window)
        assert list(window["signal_source"]) == ["rules", "rules", ""]

    def test_non_numeric_pnl_and_hold_become_zero(self):
        df = _frame([
            {"action": "sell", "signal_source": "rules", "pnl_base": "abc",
             "hold_seconds": "later"},
        ])
        window = df.copy()
        _normalize_sell_columns(window)
        assert float(window["pnl_base"].iloc[0]) == 0.0
        assert float(window["hold_seconds"].iloc[0]) == 0.0

    def test_missing_hold_column_is_created_with_zeros(self):
        df = _frame([{"action": "sell", "signal_source": "rules",
                      "pnl_base": -2.0}])
        window = df.copy()
        _normalize_sell_columns(window)
        assert "hold_seconds" in window.columns
        assert float(window["hold_seconds"].iloc[0]) == 0.0

    def test_mutates_in_place_and_returns_none(self):
        df = _frame([{"action": "sell", "pnl_base": -2.0}])
        window = df.copy()
        assert _normalize_sell_columns(window) is None
        assert "signal_source" in window.columns


class TestScreeningWindows:
    def test_lossmaker_window_rejects_empty_and_incomplete_journals(self):
        assert _lossmaker_screening_window(_frame([]), 10) is None
        assert _lossmaker_screening_window(
            _frame([{"action": "sell", "pnl_base": -1.0}]), 10) is None
        assert _lossmaker_screening_window(
            _frame([{"action": "sell", "coin": "BTC"}]), 10) is None
        assert _lossmaker_screening_window(
            _frame([{"action": "buy", "coin": "BTC", "pnl_base": -1.0}]), 10) is None

    def test_source_window_does_not_require_the_coin_column(self):
        window = _source_screening_window(
            _frame([{"action": "sell", "pnl_base": -1.0}]), 10)
        assert window is not None
        assert "coin" not in window.columns

    def test_lossmaker_window_uppercases_coin_and_lowercases_source(self):
        window = _lossmaker_screening_window(
            _frame([_sell(coin="btc", source="RULES")]), 10)
        assert window is not None
        assert list(window["coin"]) == ["BTC"]
        assert list(window["signal_source"]) == ["rules"]

    def test_nan_coin_becomes_empty_string(self):
        window = _lossmaker_screening_window(
            _frame([_sell(coin=None)]), 10)
        assert window is not None
        assert list(window["coin"]) == [""]


class TestLossmakerReasonColumn:
    def test_missing_reason_column_yields_empty_strings(self):
        window = _lossmaker_screening_window(
            _frame([{"action": "sell", "coin": "BTC", "pnl_base": -1.0}]), 10)
        assert window is not None
        reasons = _lossmaker_reason_column(window)
        assert list(reasons) == [""]
        assert list(reasons.index) == list(window.index)

    def test_nan_reason_becomes_empty_string(self):
        window = _lossmaker_screening_window(
            _frame([_sell(reason=None)]), 10)
        assert window is not None
        assert list(_lossmaker_reason_column(window)) == [""]


def _pair_kwargs(**overrides):
    base = {
        "min_sells": 2,
        "max_win_rate_pct": 50.0,
        "min_pnl_loss": 0.2,
        "min_max_hold_exit_ratio": 0.5,
        "max_avg_hold_seconds": 120.0,
    }
    base.update(overrides)
    return base


def _pair(rows, **overrides):
    """Run ``_pair_is_lossmaker`` over a screening window built like the guard does."""
    window = _lossmaker_screening_window(_frame(rows), 50)
    assert window is not None
    reasons = _lossmaker_reason_column(window)
    group = next(iter(window.groupby(["coin", "signal_source"],
                                     dropna=False)))[1]
    coin, source = group["coin"].iloc[0], group["signal_source"].iloc[0]
    kwargs = _pair_kwargs(**overrides)
    return _pair_is_lossmaker(
        coin, source, group, reasons, kwargs["min_sells"],
        kwargs["max_win_rate_pct"], kwargs["min_pnl_loss"],
        kwargs["min_max_hold_exit_ratio"], kwargs["max_avg_hold_seconds"],
    )


class TestPairIsLossmaker:
    def test_blocks_a_short_hold_losing_pair(self):
        rows = [_sell(pnl=-0.12, hold=303.0), _sell(pnl=-0.10, hold=304.0)]
        assert _pair(rows) is True

    def test_blank_coin_or_source_is_never_a_lossmaker(self):
        rows = [_sell(coin="", pnl=-0.12), _sell(coin="", pnl=-0.10)]
        assert _pair(rows) is False
        rows = [_sell(source="", pnl=-0.12), _sell(source="", pnl=-0.10)]
        assert _pair(rows) is False

    def test_group_smaller_than_min_sells_is_skipped(self):
        rows = [_sell(pnl=-0.30, hold=30.0)]
        assert _pair(rows, min_sells=2) is False
        # ``max(1, int(min_sells))`` means min_sells=0 still needs one sell.
        assert _pair(rows, min_sells=0) is True

    def test_pnl_sum_boundary_is_inclusive(self):
        # pnl_sum == -min_pnl_loss is NOT greater, so the pair stays blocked.
        rows = [_sell(pnl=-0.10, hold=10.0, reason="TARGET"),
                _sell(pnl=-0.10, hold=10.0, reason="TARGET")]
        assert _pair(rows, min_pnl_loss=0.2) is True
        rows = [_sell(pnl=-0.09, hold=10.0, reason="TARGET"),
                _sell(pnl=-0.10, hold=10.0, reason="TARGET")]
        assert _pair(rows, min_pnl_loss=0.2) is False

    def test_win_rate_boundary_is_inclusive(self):
        rows = [_sell(pnl=0.05, hold=10.0, reason="TARGET"),
                _sell(pnl=-0.30, hold=10.0, reason="TARGET")]
        # 50 % winners, equal to the threshold -> still screened.
        assert _pair(rows, max_win_rate_pct=50.0, min_pnl_loss=0.2) is True
        assert _pair(rows, max_win_rate_pct=49.0, min_pnl_loss=0.2) is False

    def test_compound_guard_blocks_only_when_both_thresholds_miss(self):
        # No MAX-HOLD-TIME exit at all (ratio 0.0 < min) and long holds:
        # the pair is considered healthy churn and is NOT blocked.
        rows = [_sell(pnl=-0.12, hold=300.0, reason="ATR-TAKE-PROFIT"),
                _sell(pnl=-0.10, hold=310.0, reason="STOP-LOSS")]
        assert _pair(rows, min_max_hold_exit_ratio=0.5,
                     max_avg_hold_seconds=120.0) is False
        # Long holds but enough MAX-HOLD-TIME exits -> blocked.
        rows = [_sell(pnl=-0.12, hold=300.0),
                _sell(pnl=-0.10, hold=310.0)]
        assert _pair(rows, min_max_hold_exit_ratio=0.5,
                     max_avg_hold_seconds=120.0) is True
        # Short holds with no MAX-HOLD-TIME exits -> blocked.
        rows = [_sell(pnl=-0.12, hold=30.0, reason="STOP-LOSS"),
                _sell(pnl=-0.10, hold=40.0, reason="STOP-LOSS")]
        assert _pair(rows, min_max_hold_exit_ratio=0.5,
                     max_avg_hold_seconds=120.0) is True

    def test_exit_ratio_match_is_case_insensitive(self):
        rows = [_sell(pnl=-0.12, hold=300.0, reason="max-hold-time"),
                _sell(pnl=-0.10, hold=310.0, reason="Max-Hold-Time")]
        assert _pair(rows, min_max_hold_exit_ratio=0.5,
                     max_avg_hold_seconds=120.0) is True

    def test_missing_reason_column_keeps_ratio_at_zero(self):
        rows = [{"action": "sell", "coin": "BTC", "signal_source": "rules",
                 "pnl_base": -0.12, "hold_seconds": 300.0},
                {"action": "sell", "coin": "BTC", "signal_source": "rules",
                 "pnl_base": -0.10, "hold_seconds": 310.0}]
        assert _pair(rows, min_max_hold_exit_ratio=0.5,
                     max_avg_hold_seconds=120.0) is False


def _source_kwargs(**overrides):
    base = {"min_sells": 2, "min_pnl_loss": 0.2, "max_profit_factor": 1.5,
            "max_avg_hold_seconds": 120.0}
    base.update(overrides)
    return base


def _source(rows, **overrides):
    window = _source_screening_window(_frame(rows), 50)
    assert window is not None
    group = next(iter(window.groupby("signal_source", dropna=False)))[1]
    source = group["signal_source"].iloc[0]
    kwargs = _source_kwargs(**overrides)
    return _source_is_degraded(
        source, group, kwargs["min_sells"], kwargs["min_pnl_loss"],
        kwargs["max_profit_factor"], kwargs["max_avg_hold_seconds"],
    )


class TestSourceIsDegraded:
    def test_blocks_losing_short_hold_churn(self):
        rows = [_sell(pnl=-0.12, hold=30.0), _sell(pnl=-0.10, hold=40.0)]
        assert _source(rows) is True

    def test_blank_source_is_never_degraded(self):
        rows = [_sell(source="", pnl=-0.12), _sell(source="", pnl=-0.10)]
        assert _source(rows) is False

    def test_group_smaller_than_min_sells_is_skipped(self):
        assert _source([_sell(pnl=-0.30, hold=30.0)], min_sells=2) is False
        assert _source([_sell(pnl=-0.30, hold=30.0)], min_sells=0) is True

    def test_profit_factor_without_losses_uses_the_sentinel(self):
        # No losing sell -> gross_loss 0 -> profit_factor 999.0, so any finite
        # max_profit_factor clears the source.
        rows = [{"action": "sell", "coin": "BTC", "signal_source": "rules",
                 "pnl_base": 0.0, "hold_seconds": 10.0}] * 3
        assert _source(rows, min_pnl_loss=0.0, max_profit_factor=998.0) is False
        assert _source(rows, min_pnl_loss=0.0, max_profit_factor=999.0) is True

    def test_avg_hold_boundary_is_inclusive(self):
        rows = [_sell(pnl=-0.12, hold=120.0), _sell(pnl=-0.10, hold=120.0)]
        assert _source(rows, max_avg_hold_seconds=120.0) is True
        rows = [_sell(pnl=-0.12, hold=121.0), _sell(pnl=-0.10, hold=120.0)]
        assert _source(rows, max_avg_hold_seconds=120.0) is False

    def test_missing_hold_column_counts_as_zero_seconds(self):
        rows = [{"action": "sell", "signal_source": "rules", "pnl_base": -0.12},
                {"action": "sell", "signal_source": "rules", "pnl_base": -0.10}]
        assert _source(rows, max_avg_hold_seconds=0.0) is True


class TestOrchestrators:
    def test_lossmaker_pairs_are_keyed_by_upper_coin_and_lower_source(self):
        df = _frame([
            _sell(coin="btc", source="RULES", pnl=-0.12),
            _sell(coin="btc", source="RULES", pnl=-0.10),
            _sell(coin="btc", source="RULES", pnl=-0.11),
        ])
        blocked = _compute_dynamic_lossmaker_entry_pairs(
            df, window=10, min_sells=3, max_win_rate_pct=45.0,
            min_pnl_loss=0.003, min_max_hold_exit_ratio=0.5,
            max_avg_hold_seconds=120.0,
        )
        assert blocked == {("BTC", "rules")}

    def test_lossmaker_pairs_empty_journal_paths_share_the_empty_result(self):
        assert _compute_dynamic_lossmaker_entry_pairs(
            _frame([]), window=10, min_sells=1, max_win_rate_pct=50.0,
            min_pnl_loss=0.2, min_max_hold_exit_ratio=0.5,
            max_avg_hold_seconds=120.0) == set()
        assert _compute_dynamic_lossmaker_entry_pairs(
            _frame([{"action": "sell", "pnl_base": -1.0}]), window=10,
            min_sells=1, max_win_rate_pct=50.0, min_pnl_loss=0.2,
            min_max_hold_exit_ratio=0.5, max_avg_hold_seconds=120.0) == set()

    def test_degraded_sources_returns_lowercased_sources(self):
        df = _frame([
            _sell(source="AI", pnl=-0.12, hold=30.0),
            _sell(source="AI", pnl=-0.10, hold=40.0),
            _sell(source="RULES", pnl=0.20, hold=30.0),
            _sell(source="RULES", pnl=0.21, hold=40.0),
        ])
        degraded = _compute_degraded_entry_sources(
            df, window=10, min_sells=2, min_pnl_loss=0.05,
            max_profit_factor=1.5, max_avg_hold_seconds=120.0,
        )
        assert degraded == {"ai"}

    def test_degraded_sources_empty_journal_paths_share_the_empty_result(self):
        assert _compute_degraded_entry_sources(
            _frame([]), window=10, min_sells=1, min_pnl_loss=0.2,
            max_profit_factor=1.5, max_avg_hold_seconds=120.0) == set()
        assert _compute_degraded_entry_sources(
            _frame([{"action": "buy", "pnl_base": -1.0}]), window=10,
            min_sells=1, min_pnl_loss=0.2, max_profit_factor=1.5,
            max_avg_hold_seconds=120.0) == set()

    def test_trading_bot_reexports_still_work(self):
        from src.trading_bot import (
            _compute_degraded_entry_sources as bot_degraded,
        )
        from src.trading_bot import (
            _compute_dynamic_lossmaker_entry_pairs as bot_lossmaker,
        )

        assert bot_lossmaker is _compute_dynamic_lossmaker_entry_pairs
        assert bot_degraded is _compute_degraded_entry_sources

    def test_window_knob_limits_which_sells_are_screened(self):
        df = _frame([
            _sell(coin="BTC", pnl=0.50, hold=10.0, reason="TARGET"),
            _sell(coin="BTC", pnl=-0.12, hold=303.0),
            _sell(coin="BTC", pnl=-0.10, hold=304.0),
        ])
        kwargs = {"window": 2, "min_sells": 2, "max_win_rate_pct": 45.0,
                  "min_pnl_loss": 0.003, "min_max_hold_exit_ratio": 0.5,
                  "max_avg_hold_seconds": 120.0}
        assert _compute_dynamic_lossmaker_entry_pairs(df, **kwargs) == {("BTC", "rules")}
        kwargs["window"] = 3
        assert _compute_dynamic_lossmaker_entry_pairs(df, **kwargs) == set()


@pytest.mark.parametrize("window,expected", [(-5, 1), (0, 1), (1, 1), (2, 2), (50, 2)])
def test_both_screening_windows_select_the_same_sells(window, expected):
    df = _frame([
        _sell(coin="BTC", pnl=-0.12),
        {"action": "buy", "coin": "ETH", "signal_source": "rules",
         "pnl_base": 1.0, "hold_seconds": 5.0, "reason": "ENTRY"},
        _sell(coin="eth", pnl=-0.10),
    ])
    pair_window = _lossmaker_screening_window(df, window)
    source_window = _source_screening_window(df, window)
    assert pair_window is not None and source_window is not None
    assert len(pair_window) == len(source_window) == expected
    assert list(pair_window.index) == list(source_window.index)
    assert list(pair_window["coin"]) == ["BTC", "ETH"][-expected:]
    assert list(pair_window["signal_source"]) == list(source_window["signal_source"])
