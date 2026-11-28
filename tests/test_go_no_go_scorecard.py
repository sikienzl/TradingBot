import pandas as pd

from src.go_no_go_scorecard import (
    ScorecardResult,
    _baseline_soft_fail_reasons,
    _compute_metrics,
    _evaluate_verdict,
    _hard_fail_reasons,
    _max_drawdown_base,
    _recent_window_soft_fail_reasons,
    _safe_float,
    _source_delta_soft_fail_reasons,
)


class TestSafeFloat:
    """Tests for _safe_float helper function."""

    def test_safe_float_converts_numeric_strings(self):
        """Test conversion of numeric strings."""
        series = pd.Series(["1.5", "2.0", "3.5"])
        result = _safe_float(series)
        expected = pd.Series([1.5, 2.0, 3.5])
        pd.testing.assert_series_equal(result, expected)

    def test_safe_float_fills_nan_with_zero(self):
        """Test that NaN values are filled with 0."""
        series = pd.Series(["1.5", "invalid", "3.5"])
        result = _safe_float(series)
        assert result.iloc[0] == 1.5
        assert result.iloc[1] == 0.0
        assert result.iloc[2] == 3.5

    def test_safe_float_handles_empty_series(self):
        """Test handling of empty series."""
        series = pd.Series([], dtype=float)
        result = _safe_float(series)
        assert len(result) == 0


class TestMaxDrawdownBase:
    """Tests for _max_drawdown_base helper function."""

    def test_max_drawdown_empty_series(self):
        """Test max drawdown with empty series."""
        series = pd.Series([], dtype=float)
        result = _max_drawdown_base(series)
        assert result == 0.0

    def test_max_drawdown_positive_series(self):
        """Test max drawdown with only positive values."""
        # Growing equity curve: [100, 110, 120, 130]
        series = pd.Series([100.0, 110.0, 120.0, 130.0])
        result = _max_drawdown_base(series)
        assert result == 0.0

    def test_max_drawdown_with_decline(self):
        """Test max drawdown calculation with decline."""
        # Equity: [100, 120, 110, 90]
        # Running max: [100, 120, 120, 120]
        # Drawdown: [0, 0, -10, -30]
        series = pd.Series([100.0, 120.0, 110.0, 90.0])
        result = _max_drawdown_base(series)
        assert result == -30.0

    def test_max_drawdown_single_value(self):
        """Test max drawdown with single value."""
        series = pd.Series([100.0])
        result = _max_drawdown_base(series)
        assert result == 0.0


def test_scorecard_drawdown_includes_starting_capital_before_first_trade():
    df = pd.DataFrame(
        {
            "action": ["sell", "sell"],
            "pnl_base": [-5.0, 10.0],
        }
    )

    metrics = _compute_metrics(df, starting_capital=100.0)

    assert metrics.max_drawdown_base == -5.0
    assert metrics.max_drawdown_pct == 5.0


class TestEvaluateVerdict:
    """Tests for _evaluate_verdict function."""

    def test_verdict_go_all_criteria_met(self):
        """Test GO verdict when all criteria are met."""
        result = _evaluate_verdict(
            closed_trades=300,
            min_closed_trades=200,
            realized_pnl=500.0,
            win_rate=55.0,
            min_win_rate=45.0,
            profit_factor=2.5,
            min_profit_factor=1.2,
            avg_pnl=1.67,
            min_avg_pnl=1.0,
            max_drawdown_pct=5.0,
            max_allowed_drawdown_pct=10.0,
            recent_closed_trades=100,
            recent_realized_pnl=50.0,
            min_recent_realized_pnl=0.0,
            recent_win_rate=55.0,
            min_recent_win_rate=45.0,
            catboost_closed_trades=120,
            catboost_realized_pnl=2.0,
            rules_closed_trades=130,
            rules_realized_pnl=1.5,
            min_catboost_vs_rules_pnl_delta=-0.05,
            min_source_trades_for_delta=50,
        )
        assert result.verdict == "GO"
        assert "All defined scorecard criteria met" in result.reasons[0]

    def test_verdict_hard_fail_too_few_trades(self):
        """Test NO-GO for hard fail: too few trades."""
        result = _evaluate_verdict(
            closed_trades=50,
            min_closed_trades=200,
            realized_pnl=500.0,
            win_rate=55.0,
            min_win_rate=45.0,
            profit_factor=2.5,
            min_profit_factor=1.2,
            avg_pnl=1.67,
            min_avg_pnl=1.0,
            max_drawdown_pct=5.0,
            max_allowed_drawdown_pct=10.0,
        )
        assert result.verdict == "NO-GO"
        assert any("Too few closed trades" in r for r in result.reasons)

    def test_verdict_hard_fail_negative_pnl(self):
        """Test NO-GO for hard fail: negative PnL."""
        result = _evaluate_verdict(
            closed_trades=300,
            min_closed_trades=200,
            realized_pnl=-100.0,
            win_rate=45.0,
            min_win_rate=45.0,
            profit_factor=2.5,
            min_profit_factor=1.2,
            avg_pnl=1.67,
            min_avg_pnl=1.0,
            max_drawdown_pct=5.0,
            max_allowed_drawdown_pct=10.0,
        )
        assert result.verdict == "NO-GO"
        assert any("not positive" in r for r in result.reasons)

    def test_verdict_hard_fail_profit_factor_below_1(self):
        """Test NO-GO for hard fail: profit factor < 1."""
        result = _evaluate_verdict(
            closed_trades=300,
            min_closed_trades=200,
            realized_pnl=500.0,
            win_rate=55.0,
            min_win_rate=45.0,
            profit_factor=0.8,
            min_profit_factor=1.2,
            avg_pnl=1.67,
            min_avg_pnl=1.0,
            max_drawdown_pct=5.0,
            max_allowed_drawdown_pct=10.0,
        )
        assert result.verdict == "NO-GO"
        assert any("Profit factor below 1.0" in r for r in result.reasons)

    def test_verdict_hard_fail_excessive_drawdown(self):
        """Test NO-GO for hard fail: excessive drawdown."""
        result = _evaluate_verdict(
            closed_trades=300,
            min_closed_trades=200,
            realized_pnl=500.0,
            win_rate=55.0,
            min_win_rate=45.0,
            profit_factor=2.5,
            min_profit_factor=1.2,
            avg_pnl=1.67,
            min_avg_pnl=1.0,
            max_drawdown_pct=25.0,
            max_allowed_drawdown_pct=10.0,
        )
        assert result.verdict == "NO-GO"
        assert any("significantly too high" in r for r in result.reasons)

    def test_verdict_hold_soft_fail_low_trade_count(self):
        """Test HOLD verdict for soft fail: low trade count."""
        result = _evaluate_verdict(
            closed_trades=150,
            min_closed_trades=200,
            realized_pnl=500.0,
            win_rate=55.0,
            min_win_rate=45.0,
            profit_factor=2.5,
            min_profit_factor=1.2,
            avg_pnl=1.67,
            min_avg_pnl=1.0,
            max_drawdown_pct=5.0,
            max_allowed_drawdown_pct=10.0,
        )
        assert result.verdict == "HOLD"
        assert any("Trade count still too low" in r for r in result.reasons)

    def test_verdict_hold_soft_fail_low_win_rate(self):
        """Test HOLD verdict for soft fail: low win rate."""
        result = _evaluate_verdict(
            closed_trades=300,
            min_closed_trades=200,
            realized_pnl=500.0,
            win_rate=40.0,
            min_win_rate=45.0,
            profit_factor=2.5,
            min_profit_factor=1.2,
            avg_pnl=1.67,
            min_avg_pnl=1.0,
            max_drawdown_pct=5.0,
            max_allowed_drawdown_pct=10.0,
        )
        assert result.verdict == "HOLD"
        assert any("Win rate too low" in r for r in result.reasons)

    def test_verdict_hold_soft_fail_low_profit_factor(self):
        """Test HOLD verdict for soft fail: low profit factor."""
        result = _evaluate_verdict(
            closed_trades=300,
            min_closed_trades=200,
            realized_pnl=500.0,
            win_rate=55.0,
            min_win_rate=45.0,
            profit_factor=1.1,
            min_profit_factor=1.2,
            avg_pnl=1.67,
            min_avg_pnl=1.0,
            max_drawdown_pct=5.0,
            max_allowed_drawdown_pct=10.0,
        )
        assert result.verdict == "HOLD"
        assert any("Profit factor too low" in r for r in result.reasons)

    def test_verdict_hold_soft_fail_high_drawdown(self):
        """Test HOLD verdict for soft fail: high drawdown."""
        result = _evaluate_verdict(
            closed_trades=300,
            min_closed_trades=200,
            realized_pnl=500.0,
            win_rate=55.0,
            min_win_rate=45.0,
            profit_factor=2.5,
            min_profit_factor=1.2,
            avg_pnl=1.67,
            min_avg_pnl=1.0,
            max_drawdown_pct=12.0,
            max_allowed_drawdown_pct=10.0,
        )
        assert result.verdict == "HOLD"
        assert any("Max drawdown too high" in r for r in result.reasons)

    def test_verdict_hold_soft_fail_recent_pnl(self):
        """Test HOLD verdict when recent window PnL is below threshold."""
        result = _evaluate_verdict(
            closed_trades=300,
            min_closed_trades=200,
            realized_pnl=500.0,
            win_rate=55.0,
            min_win_rate=45.0,
            profit_factor=2.5,
            min_profit_factor=1.2,
            avg_pnl=1.67,
            min_avg_pnl=1.0,
            max_drawdown_pct=5.0,
            max_allowed_drawdown_pct=10.0,
            recent_closed_trades=100,
            recent_realized_pnl=-0.2,
            min_recent_realized_pnl=0.0,
        )
        assert result.verdict == "HOLD"
        assert any("Recent PnL too low" in r for r in result.reasons)

    def test_verdict_hold_soft_fail_catboost_underperformance(self):
        """Test HOLD verdict when CatBoost trails rules beyond allowed delta."""
        result = _evaluate_verdict(
            closed_trades=300,
            min_closed_trades=200,
            realized_pnl=500.0,
            win_rate=55.0,
            min_win_rate=45.0,
            profit_factor=2.5,
            min_profit_factor=1.2,
            avg_pnl=1.67,
            min_avg_pnl=1.0,
            max_drawdown_pct=5.0,
            max_allowed_drawdown_pct=10.0,
            catboost_closed_trades=120,
            catboost_realized_pnl=-0.3,
            rules_closed_trades=140,
            rules_realized_pnl=0.4,
            min_catboost_vs_rules_pnl_delta=-0.05,
            min_source_trades_for_delta=50,
        )
        assert result.verdict == "HOLD"
        assert any("CatBoost underperforms rules" in r for r in result.reasons)

    def test_verdict_multiple_soft_failures(self):
        """Test HOLD with multiple soft failures."""
        result = _evaluate_verdict(
            closed_trades=100,
            min_closed_trades=200,
            realized_pnl=50.0,
            win_rate=40.0,
            min_win_rate=45.0,
            profit_factor=1.1,
            min_profit_factor=1.2,
            avg_pnl=0.5,
            min_avg_pnl=1.0,
            max_drawdown_pct=12.0,
            max_allowed_drawdown_pct=10.0,
        )
        assert result.verdict == "HOLD"
        assert len(result.reasons) > 1


# ---------------------------------------------------------------------------
# Verdict pipeline - pinned behaviour of the extracted stages
# ---------------------------------------------------------------------------

# A metric set that trips none of the gates, used as the neutral baseline.
_PASSING = {
    "closed_trades": 300,
    "min_closed_trades": 200,
    "realized_pnl": 500.0,
    "win_rate": 55.0,
    "min_win_rate": 45.0,
    "profit_factor": 2.5,
    "min_profit_factor": 1.2,
    "avg_pnl": 1.67,
    "min_avg_pnl": 1.0,
    "max_drawdown_pct": 5.0,
    "max_allowed_drawdown_pct": 10.0,
}


def _hard(**overrides):
    kwargs = {
        "closed_trades": _PASSING["closed_trades"],
        "min_closed_trades": _PASSING["min_closed_trades"],
        "realized_pnl": _PASSING["realized_pnl"],
        "profit_factor": _PASSING["profit_factor"],
        "max_drawdown_pct": _PASSING["max_drawdown_pct"],
        "max_allowed_drawdown_pct": _PASSING["max_allowed_drawdown_pct"],
    }
    kwargs.update(overrides)
    return _hard_fail_reasons(**kwargs)


def _baseline(**overrides):
    kwargs = {
        "closed_trades": _PASSING["closed_trades"],
        "min_closed_trades": _PASSING["min_closed_trades"],
        "win_rate": _PASSING["win_rate"],
        "min_win_rate": _PASSING["min_win_rate"],
        "profit_factor": _PASSING["profit_factor"],
        "min_profit_factor": _PASSING["min_profit_factor"],
        "avg_pnl": _PASSING["avg_pnl"],
        "min_avg_pnl": _PASSING["min_avg_pnl"],
        "max_drawdown_pct": _PASSING["max_drawdown_pct"],
        "max_allowed_drawdown_pct": _PASSING["max_allowed_drawdown_pct"],
    }
    kwargs.update(overrides)
    return _baseline_soft_fail_reasons(**kwargs)


def _recent(**overrides):
    kwargs = {
        "recent_closed_trades": 100,
        "recent_realized_pnl": 50.0,
        "min_recent_realized_pnl": 0.0,
        "recent_win_rate": 55.0,
        "min_recent_win_rate": 45.0,
    }
    kwargs.update(overrides)
    return _recent_window_soft_fail_reasons(**kwargs)


def _delta(**overrides):
    kwargs = {
        "catboost_closed_trades": 120,
        "catboost_realized_pnl": 2.0,
        "rules_closed_trades": 130,
        "rules_realized_pnl": 1.5,
        "min_catboost_vs_rules_pnl_delta": -0.05,
        "min_source_trades_for_delta": 50,
    }
    kwargs.update(overrides)
    return _source_delta_soft_fail_reasons(**kwargs)


class TestHardFailReasons:
    """Pinned behaviour of the hard no-go stage."""

    def test_no_hard_fails_for_a_clean_metric_set(self):
        assert _hard() == []

    def test_reports_every_hard_fail_instead_of_stopping_at_the_first(self):
        reasons = _hard(
            closed_trades=0,
            realized_pnl=-1.0,
            profit_factor=0.5,
            max_drawdown_pct=99.0,
        )
        assert len(reasons) == 4
        assert "Too few closed trades" in reasons[0]
        assert "Realized PnL not positive" in reasons[1]
        assert "Profit factor below 1.0" in reasons[2]
        assert "Max drawdown significantly too high" in reasons[3]

    def test_trade_floor_is_half_the_minimum_rounded_down(self):
        # int() truncates, so 101 needs 50 closed trades, not 51.
        assert _hard(closed_trades=50, min_closed_trades=101) == []
        assert len(_hard(closed_trades=49, min_closed_trades=101)) == 1

    def test_trade_floor_never_drops_below_one(self):
        # min_closed_trades 0 and 1 both floor the requirement at one trade.
        assert _hard(closed_trades=1, min_closed_trades=0) == []
        assert _hard(closed_trades=1, min_closed_trades=1) == []
        assert len(_hard(closed_trades=0, min_closed_trades=0)) == 1
        assert len(_hard(closed_trades=0, min_closed_trades=1)) == 1

    def test_zero_realized_pnl_is_a_hard_fail(self):
        assert len(_hard(realized_pnl=0.0)) == 1
        assert _hard(realized_pnl=1e-9) == []

    def test_profit_factor_exactly_one_is_not_a_hard_fail(self):
        assert _hard(profit_factor=1.0) == []
        assert len(_hard(profit_factor=0.9999)) == 1

    def test_drawdown_may_reach_one_and_a_half_times_the_limit(self):
        assert _hard(max_drawdown_pct=15.0, max_allowed_drawdown_pct=10.0) == []
        assert len(_hard(max_drawdown_pct=15.01,
                        max_allowed_drawdown_pct=10.0)) == 1

    def test_message_quotes_the_recomputed_floor(self):
        reasons = _hard(closed_trades=10, min_closed_trades=101)
        assert reasons == [
            "Too few closed trades: 10 < 50 (Hard-Fail)"
        ]

    def test_zero_allowed_drawdown_scales_the_hard_limit_to_zero(self):
        # 1.5 * 0.0 == 0.0, so any positive drawdown is a hard fail.
        assert _hard(max_drawdown_pct=0.0, max_allowed_drawdown_pct=0.0) == []
        assert len(_hard(max_drawdown_pct=0.01,
                         max_allowed_drawdown_pct=0.0)) == 1


class TestBaselineSoftFailReasons:
    """Pinned behaviour of the all-time soft-fail stage."""

    def test_no_soft_fails_for_a_clean_metric_set(self):
        assert _baseline() == []

    def test_reports_every_soft_fail_in_gate_order(self):
        reasons = _baseline(
            closed_trades=100,
            win_rate=40.0,
            profit_factor=1.1,
            avg_pnl=0.5,
            max_drawdown_pct=12.0,
        )
        assert len(reasons) == 5
        assert [r.split(":")[0] for r in reasons] == [
            "Trade count still too low",
            "Win rate too low",
            "Profit factor too low",
            "Avg PnL/trade too low",
            "Max drawdown too high",
        ]

    def test_thresholds_are_compared_inclusively(self):
        # Meeting a threshold exactly is not a soft fail.
        assert _baseline(
            closed_trades=200,
            win_rate=45.0,
            profit_factor=1.2,
            avg_pnl=1.0,
            max_drawdown_pct=10.0,
        ) == []

    def test_zero_minimums_disable_the_corresponding_gate(self):
        assert _baseline(min_closed_trades=0, min_win_rate=0.0,
                         min_profit_factor=0.0, min_avg_pnl=0.0) == []

    def test_zero_allowed_drawdown_only_fails_on_positive_drawdown(self):
        assert _baseline(max_drawdown_pct=0.0, max_allowed_drawdown_pct=0.0) == []
        assert len(_baseline(max_drawdown_pct=0.01,
                             max_allowed_drawdown_pct=0.0)) == 1

    def test_reasons_render_the_thresholds_they_violate(self):
        assert _baseline(win_rate=44.5) == ["Win rate too low: 44.50% < 45.00%"]
        assert _baseline(profit_factor=1.195) == [
            "Profit factor too low: 1.1950 < 1.2000"
        ]
        assert _baseline(avg_pnl=0.999999) == [
            "Avg PnL/trade too low: 0.999999 < 1.000000"
        ]


class TestRecentWindowSoftFailReasons:
    """Pinned behaviour of the rolling-window stage."""

    def test_no_soft_fails_for_a_healthy_window(self):
        assert _recent() == []

    def test_an_empty_window_skips_both_recent_gates(self):
        # recent_closed_trades == 0 short-circuits even hopeless-looking values.
        assert _recent(recent_closed_trades=0, recent_realized_pnl=-999.0,
                       recent_win_rate=0.0, min_recent_win_rate=99.0) == []

    def test_a_single_closed_trade_is_enough_to_enable_the_gates(self):
        assert len(_recent(recent_closed_trades=1,
                           recent_realized_pnl=-0.0001)) == 1
        assert len(_recent(recent_closed_trades=1,
                           recent_win_rate=44.99)) == 1

    def test_reports_both_recent_fails_together(self):
        reasons = _recent(recent_realized_pnl=-0.2, recent_win_rate=40.0)
        assert reasons == [
            "Recent PnL too low: -0.200000 < 0.000000",
            "Recent win rate too low: 40.00% < 45.00%",
        ]

    def test_thresholds_are_compared_inclusively(self):
        assert _recent(recent_realized_pnl=0.0, recent_win_rate=45.0) == []

    def test_the_default_floor_disables_the_pnl_gate(self):
        assert _recent(min_recent_realized_pnl=-1e18,
                       recent_realized_pnl=-1e17) == []


class TestSourceDeltaSoftFailReasons:
    """Pinned behaviour of the CatBoost-vs-rules stage."""

    def test_no_soft_fail_when_catboost_leads(self):
        assert _delta() == []

    def test_flags_a_delta_below_the_allowed_minimum(self):
        assert _delta(catboost_realized_pnl=-0.3, rules_realized_pnl=0.4) == [
            "CatBoost underperforms rules too much: delta=-0.700000 < -0.050000"
        ]

    def test_delta_exactly_at_the_minimum_is_accepted(self):
        assert _delta(catboost_realized_pnl=-0.05, rules_realized_pnl=0.0) == []

    def test_both_sources_need_their_sample_minimum(self):
        # One source short of the minimum and the gate is skipped entirely.
        assert _delta(catboost_closed_trades=49,
                      catboost_realized_pnl=-99.0) == []
        assert _delta(rules_closed_trades=49, rules_realized_pnl=99.0) == []
        assert len(_delta(catboost_closed_trades=50, rules_closed_trades=50,
                          catboost_realized_pnl=-99.0)) == 1

    def test_zero_sample_minimum_keeps_the_gate_active_for_empty_sources(self):
        # 0 >= 0 holds, so the delta (0.0) is still compared.
        assert _delta(catboost_closed_trades=0, rules_closed_trades=0,
                      catboost_realized_pnl=0.0, rules_realized_pnl=0.0,
                      min_source_trades_for_delta=0,
                      min_catboost_vs_rules_pnl_delta=-0.05) == []
        assert len(_delta(catboost_closed_trades=0, rules_closed_trades=0,
                          catboost_realized_pnl=0.0, rules_realized_pnl=0.0,
                          min_source_trades_for_delta=0,
                          min_catboost_vs_rules_pnl_delta=0.1)) == 1

    def test_the_default_floor_disables_the_gate(self):
        assert _delta(min_catboost_vs_rules_pnl_delta=-1e18,
                      catboost_realized_pnl=-1e17) == []


class TestVerdictStageComposition:
    """The orchestrator must assemble the stages exactly as before."""

    def test_hard_fails_short_circuit_every_soft_gate(self):
        result = _evaluate_verdict(
            closed_trades=0,
            min_closed_trades=200,
            realized_pnl=-1.0,
            win_rate=0.0,
            min_win_rate=45.0,
            profit_factor=0.5,
            min_profit_factor=1.2,
            avg_pnl=-5.0,
            min_avg_pnl=1.0,
            max_drawdown_pct=99.0,
            max_allowed_drawdown_pct=10.0,
            recent_closed_trades=100,
            recent_realized_pnl=-9.0,
            min_recent_realized_pnl=0.0,
            recent_win_rate=0.0,
            min_recent_win_rate=45.0,
            catboost_closed_trades=120,
            catboost_realized_pnl=-9.0,
            rules_closed_trades=130,
            rules_realized_pnl=9.0,
            min_catboost_vs_rules_pnl_delta=-0.05,
            min_source_trades_for_delta=50,
        )
        assert result.verdict == "NO-GO"
        assert len(result.reasons) == 4
        assert all("(Hard-Fail)" in reason for reason in result.reasons)

    def test_soft_reasons_keep_stage_order(self):
        result = _evaluate_verdict(
            closed_trades=150,
            min_closed_trades=200,
            realized_pnl=500.0,
            win_rate=40.0,
            min_win_rate=45.0,
            profit_factor=1.1,
            min_profit_factor=1.2,
            avg_pnl=0.5,
            min_avg_pnl=1.0,
            max_drawdown_pct=12.0,
            max_allowed_drawdown_pct=10.0,
            recent_closed_trades=100,
            recent_realized_pnl=-0.2,
            min_recent_realized_pnl=0.0,
            recent_win_rate=40.0,
            min_recent_win_rate=45.0,
            catboost_closed_trades=120,
            catboost_realized_pnl=-0.3,
            rules_closed_trades=140,
            rules_realized_pnl=0.4,
            min_catboost_vs_rules_pnl_delta=-0.05,
            min_source_trades_for_delta=50,
        )
        assert result.verdict == "HOLD"
        assert len(result.reasons) == 8
        assert [reason.split(":")[0] for reason in result.reasons] == [
            "Trade count still too low",
            "Win rate too low",
            "Profit factor too low",
            "Avg PnL/trade too low",
            "Max drawdown too high",
            "Recent PnL too low",
            "Recent win rate too low",
            "CatBoost underperforms rules too much",
        ]

    def test_optional_arguments_default_to_disabled_gates(self):
        result = _evaluate_verdict(**_PASSING)
        assert result.verdict == "GO"
        assert result.reasons == ["All defined scorecard criteria met."]

    def test_go_reason_is_a_single_fixed_sentence(self):
        result = _evaluate_verdict(**_PASSING)
        assert len(result.reasons) == 1
        assert result.reasons[0] == "All defined scorecard criteria met."

    def test_a_trade_count_above_the_hard_floor_still_holds(self):
        # 150 trades is above the hard floor (100) but below the soft minimum.
        result = _evaluate_verdict(**{**_PASSING, "closed_trades": 150})
        assert result.verdict == "HOLD"
        assert result.reasons == ["Trade count still too low: 150 < 200"]

    def test_the_hard_and_soft_drawdown_bands_are_disjoint(self):
        soft = _evaluate_verdict(**{**_PASSING, "max_drawdown_pct": 12.0})
        hard = _evaluate_verdict(**{**_PASSING, "max_drawdown_pct": 15.5})
        assert soft.verdict == "HOLD"
        assert hard.verdict == "NO-GO"


class TestComputeMetrics:
    """Tests for _compute_metrics helper function."""

    def test_compute_metrics_with_closed_trades(self):
        df = pd.DataFrame([
            {"action": "buy", "pnl_base": 0.0},
            {"action": "sell", "pnl_base": 2.0},
            {"action": "sell", "pnl_base": -1.0},
            {"action": "sell", "pnl_base": 3.0},
        ])

        result = _compute_metrics(df, starting_capital=20.0)

        assert result.closed_trades == 3
        assert result.realized_pnl == 4.0
        assert result.avg_pnl == 4.0 / 3.0
        assert result.win_rate == (2.0 / 3.0) * 100.0
        assert result.gross_profit == 5.0
        assert result.gross_loss == 1.0
        assert result.profit_factor == 5.0
        assert result.max_drawdown_base == -1.0
        assert result.max_drawdown_pct == 5.0
        assert result.recent_closed_trades == 3
        assert result.recent_realized_pnl == 4.0
        assert result.recent_win_rate == (2.0 / 3.0) * 100.0

    def test_compute_metrics_without_closed_trades(self):
        df = pd.DataFrame([
            {"action": "buy", "pnl_base": 0.0},
        ])

        result = _compute_metrics(df, starting_capital=20.0)

        assert result.closed_trades == 0
        assert result.realized_pnl == 0.0
        assert result.avg_pnl == 0.0
        assert result.win_rate == 0.0
        assert result.gross_profit == 0.0
        assert result.gross_loss == 0.0
        assert result.max_drawdown_base == 0.0
        assert result.max_drawdown_pct == 0.0
        assert result.recent_closed_trades == 0
        assert result.catboost_closed_trades == 0
        assert result.rules_closed_trades == 0

    def test_compute_metrics_counts_break_even_separately(self):
        df = pd.DataFrame([
            {"action": "sell", "pnl_base": 1.0, "signal_source": "catboost"},
            {"action": "sell", "pnl_base": -1.0, "signal_source": "rules"},
            {"action": "sell", "pnl_base": 0.0, "signal_source": "rules"},
        ])

        result = _compute_metrics(df, starting_capital=20.0)

        assert result.closed_trades == 3
        assert result.win_rate == (1.0 / 3.0) * 100.0
        assert result.break_even_trades == 1
        assert result.recent_break_even_trades == 1
        assert result.catboost_break_even_trades == 0
        assert result.rules_break_even_trades == 1


class TestScorecardResultDataclass:
    """Tests for ScorecardResult dataclass."""

    def test_scorecard_result_creation(self):
        """Test ScorecardResult creation."""
        result = ScorecardResult(
            verdict="GO",
            reasons=["Test reason"]
        )
        assert result.verdict == "GO"
        assert len(result.reasons) == 1
        assert result.reasons[0] == "Test reason"
