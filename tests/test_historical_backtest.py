import pandas as pd
import pytest

from src.historical_backtest import (
    HistoricalRuleBacktester,
    ReplaySettings,
    _drop_incomplete_candles,
    _normalize_ohlcv_columns,
    _require_ohlcv_columns,
    _validate_ohlcv_candles,
    load_ohlcv,
)
from src.strategy_rules import rule_recommendation


def test_rule_recommendation_matches_live_rules():
    assert rule_recommendation(25, 12, 10, 13) == ("STRONG BUY", 90)
    assert rule_recommendation(35, 12, 10, 11) == ("BUY", 75)
    assert rule_recommendation(75, 8, 10, 7) == ("SELL", 10)
    assert rule_recommendation(65, 8, 10, 9) == ("WEAK SELL", 25)
    assert rule_recommendation(float("nan"), 8, 10, 9) == ("HOLD", 50)


def test_replay_executes_on_next_bar_open_and_applies_costs():
    times = pd.date_range("2026-01-01", periods=3, freq="h", tz="UTC")
    data = pd.DataFrame([
        {
            "timestamp": times[0], "coin": "ETH", "open": 10, "high": 10,
            "low": 10, "close": 10, "volume": 100, "recommendation": "HOLD",
            "score": 50, "quote_volume_24h": 100_000,
        },
        {
            "timestamp": times[1], "coin": "ETH", "open": 11, "high": 11,
            "low": 11, "close": 11, "volume": 100, "recommendation": "BUY",
            "score": 75, "quote_volume_24h": 100_000,
        },
        {
            "timestamp": times[2], "coin": "ETH", "open": 12, "high": 13,
            "low": 12, "close": 13, "volume": 100, "recommendation": "SELL",
            "score": 10, "quote_volume_24h": 100_000,
        },
    ])
    settings = ReplaySettings(
        initial_cash=100,
        fee_rate=0.01,
        slippage=0.02,
        risk_pct=1.0,
        trade_amount=50,
        min_trade_amount=5,
        max_open_trades=1,
        min_volume_base=0,
        top_n=1,
        stop_loss_pct=0.5,
        take_profit_pct=0.5,
        excluded_coins=frozenset(),
    )

    result = HistoricalRuleBacktester(data, settings).run()

    assert [(trade["action"], trade["timestamp"]) for trade in result["trades"]] == [
        ("buy", times[2]),
        ("sell", times[2]),
    ]
    assert result["trades"][0]["price"] == pytest.approx(12 * 1.02)
    assert result["trades"][1]["price"] == pytest.approx(13 * 0.98)
    amount = 50 / (12 * 1.02 * 1.01)
    expected_cash = 50 + amount * (13 * 0.98) * 0.99
    assert result["end_cash"] == pytest.approx(expected_cash)


def test_holdout_replay_uses_pre_split_signal_but_starts_with_cash():
    times = pd.date_range("2026-01-01", periods=3, freq="h", tz="UTC")
    data = pd.DataFrame([
        {
            "timestamp": times[0], "coin": "ETH", "open": 10, "high": 10,
            "low": 10, "close": 10, "volume": 100, "recommendation": "BUY",
            "score": 75, "quote_volume_24h": 100_000,
        },
        {
            "timestamp": times[1], "coin": "ETH", "open": 11, "high": 11,
            "low": 11, "close": 11, "volume": 100, "recommendation": "HOLD",
            "score": 50, "quote_volume_24h": 100_000,
        },
        {
            "timestamp": times[2], "coin": "ETH", "open": 12, "high": 12,
            "low": 12, "close": 12, "volume": 100, "recommendation": "HOLD",
            "score": 50, "quote_volume_24h": 100_000,
        },
    ])
    settings = ReplaySettings(
        initial_cash=100, trade_amount=50, min_trade_amount=5,
        risk_pct=1.0,
        min_volume_base=0, excluded_coins=frozenset(),
        stop_loss_pct=0.5, take_profit_pct=0.5,
    )

    result = HistoricalRuleBacktester(data, settings).run(start_time=times[1])

    assert result["trades"][0]["timestamp"] == times[1]
    assert result["trades"][0]["price"] == pytest.approx(11 * 1.001)
    assert result["start_cash"] == 100


def test_replay_selects_universe_using_only_previous_candle_volume():
    times = pd.date_range("2026-01-01", periods=2, freq="h", tz="UTC")
    data = pd.DataFrame([
        {
            "timestamp": times[0], "coin": "ETH", "open": 10, "high": 10,
            "low": 10, "close": 10, "volume": 100, "recommendation": "BUY",
            "score": 75, "quote_volume_24h": 100_000,
        },
        {
            "timestamp": times[0], "coin": "SOL", "open": 10, "high": 10,
            "low": 10, "close": 10, "volume": 100, "recommendation": "BUY",
            "score": 75, "quote_volume_24h": 1,
        },
        {
            "timestamp": times[1], "coin": "ETH", "open": 11, "high": 11,
            "low": 11, "close": 11, "volume": 100, "recommendation": "HOLD",
            "score": 50, "quote_volume_24h": 1,
        },
        {
            "timestamp": times[1], "coin": "SOL", "open": 11, "high": 11,
            "low": 11, "close": 11, "volume": 100, "recommendation": "HOLD",
            "score": 50, "quote_volume_24h": 100_000,
        },
    ])
    settings = ReplaySettings(
        initial_cash=100, risk_pct=1, trade_amount=10,
        min_trade_amount=5, min_volume_base=50_000, top_n=1,
        excluded_coins=frozenset(), stop_loss_pct=0.5, take_profit_pct=0.5,
    )

    result = HistoricalRuleBacktester(data, settings).run()

    assert result["trades"][0]["coin"] == "ETH"


def test_replay_honors_recent_pnl_guard():
    times = pd.date_range("2026-01-01", periods=2, freq="h", tz="UTC")
    data = pd.DataFrame([
        {
            "timestamp": timestamp, "coin": "ETH", "open": 10, "high": 10,
            "low": 10, "close": 10, "volume": 100, "recommendation": "BUY",
            "score": 75, "quote_volume_24h": 100_000,
        }
        for timestamp in times
    ])
    settings = ReplaySettings(
        initial_cash=100, min_volume_base=0, excluded_coins=frozenset(),
        recent_pnl_guard_min_trades=1,
    )
    backtester = HistoricalRuleBacktester(data, settings)

    assert backtester._recent_pnl_guard_active([-1.0])
    assert not backtester._recent_pnl_guard_active([1.0])


def test_holdout_carries_training_guard_history_without_carrying_positions():
    times = pd.date_range("2026-01-01", periods=2, freq="h", tz="UTC")
    data = pd.DataFrame([
        {
            "timestamp": timestamp, "coin": "ETH", "open": 10, "high": 10,
            "low": 10, "close": 10, "volume": 100, "recommendation": "BUY",
            "score": 75, "quote_volume_24h": 100_000,
        }
        for timestamp in times
    ])
    settings = ReplaySettings(
        initial_cash=100, min_volume_base=0, excluded_coins=frozenset(),
        recent_pnl_guard_min_trades=1,
    )

    result = HistoricalRuleBacktester(data, settings).run(
        start_time=times[1], prior_closed_pnls=[-1.0]
    )

    assert result["trades"] == []
    assert result["end_cash"] == 100


def test_load_ohlcv_rejects_duplicate_rows(tmp_path):
    path = tmp_path / "ohlcv.csv"
    pd.DataFrame([
        {"timestamp": "2026-01-01T00:00:00Z", "coin": "ETH", "open": 1,
         "high": 1, "low": 1, "close": 1, "volume": 1},
        {"timestamp": "2026-01-01T00:00:00Z", "coin": "ETH", "open": 1,
         "high": 1, "low": 1, "close": 1, "volume": 1},
    ]).to_csv(path, index=False)

    with pytest.raises(ValueError, match="duplicate"):
        load_ohlcv(path, ReplaySettings())


def _valid_frame() -> pd.DataFrame:
    return pd.DataFrame([
        {"timestamp": "2026-01-01T00:00:00Z", "coin": " ada ", "open": 1.0,
         "high": 1.2, "low": 0.9, "close": 1.1, "volume": 100.0},
        {"timestamp": "2026-01-01T01:00:00Z", "coin": "XLM", "open": 2.0,
         "high": 2.2, "low": 1.9, "close": 2.1, "volume": 200.0},
    ])


def test_require_ohlcv_columns_lists_every_missing_column_sorted():
    frame = _valid_frame().drop(columns=["volume", "coin"])

    with pytest.raises(ValueError, match="coin, volume"):
        _require_ohlcv_columns(frame)

    assert _require_ohlcv_columns(_valid_frame()) == {
        "timestamp", "coin", "open", "high", "low", "close", "volume",
    }


def test_normalize_ohlcv_columns_coerces_timestamps_coins_and_numbers():
    frame = _valid_frame()

    normalized = _normalize_ohlcv_columns(frame)

    assert normalized["timestamp"].dt.tz is not None
    assert list(normalized["coin"]) == ["ADA", "XLM"]
    assert normalized["close"].dtype == "float64"


def test_normalize_ohlcv_columns_rejects_bad_rows():
    bad_timestamp = _valid_frame()
    bad_timestamp.loc[0, "timestamp"] = "not-a-date"
    with pytest.raises(ValueError, match="invalid timestamps"):
        _normalize_ohlcv_columns(bad_timestamp)

    blank_coin = _valid_frame()
    blank_coin.loc[1, "coin"] = "   "
    with pytest.raises(ValueError, match="coin symbols must not be empty"):
        _normalize_ohlcv_columns(blank_coin)

    non_numeric = _valid_frame()
    non_numeric["close"] = non_numeric["close"].astype(object)
    non_numeric.loc[0, "close"] = "abc"
    with pytest.raises(ValueError, match="invalid numeric values"):
        _normalize_ohlcv_columns(non_numeric)


def test_validate_ohlcv_candles_rejects_impossible_candles():
    zero_price = _valid_frame()
    zero_price.loc[0, "close"] = 0.0
    with pytest.raises(ValueError, match="prices must be greater than zero"):
        _validate_ohlcv_candles(_normalize_ohlcv_columns(zero_price))

    negative_volume = _valid_frame()
    negative_volume.loc[0, "volume"] = -1.0
    with pytest.raises(ValueError, match="volume must be non-negative"):
        _validate_ohlcv_candles(_normalize_ohlcv_columns(negative_volume))

    high_below_low = _valid_frame()
    high_below_low.loc[0, "high"] = 0.5
    with pytest.raises(ValueError, match="high is lower than another price"):
        _validate_ohlcv_candles(_normalize_ohlcv_columns(high_below_low))

    low_above_high = _valid_frame()
    # open/close stay below the low, so the high check passes and the low
    # check is the one that rejects the candle.
    low_above_high.loc[0, "high"] = 2.0
    low_above_high.loc[0, "low"] = 1.5
    with pytest.raises(ValueError, match="low is higher than another price"):
        _validate_ohlcv_candles(_normalize_ohlcv_columns(low_above_high))

    assert _validate_ohlcv_candles(_normalize_ohlcv_columns(_valid_frame())) is None


def test_drop_incomplete_candles_sorts_and_drops_running_period():
    frame = pd.DataFrame([
        {"timestamp": "2026-01-01T01:00:00Z", "coin": "XLM", "open": 2.0,
         "high": 2.2, "low": 1.9, "close": 2.1, "volume": 200.0},
        {"timestamp": "2026-01-01T00:00:00Z", "coin": "ADA", "open": 1.0,
         "high": 1.2, "low": 0.9, "close": 1.1, "volume": 100.0},
        {"timestamp": "2026-01-01T00:00:00Z", "coin": "XLM", "open": 3.0,
         "high": 3.2, "low": 2.9, "close": 3.1, "volume": 300.0},
    ])

    kept = _drop_incomplete_candles(
        _normalize_ohlcv_columns(frame), ReplaySettings(timeframe_seconds=3600)
    )

    assert list(kept["timestamp"]) == [
        pd.Timestamp("2026-01-01T00:00:00Z"),
        pd.Timestamp("2026-01-01T00:00:00Z"),
        pd.Timestamp("2026-01-01T01:00:00Z"),
    ]
    assert list(kept["coin"]) == ["ADA", "XLM", "XLM"]

    now = pd.Timestamp.now(tz="UTC")
    running = _valid_frame()
    running["timestamp"] = now
    with pytest.raises(ValueError, match="No completed OHLCV candles remain"):
        _drop_incomplete_candles(
            _normalize_ohlcv_columns(running), ReplaySettings(timeframe_seconds=3600)
        )


def test_validate_setting_groups_raise_their_own_messages():
    settings = ReplaySettings()
    assert settings.validate() is None

    with pytest.raises(ValueError, match="initial_cash must be greater than zero"):
        ReplaySettings(initial_cash=0).validate()
    with pytest.raises(ValueError, match="fee_rate and slippage"):
        ReplaySettings(fee_rate=1.0).validate()
    with pytest.raises(ValueError, match="indicator periods and top_n"):
        ReplaySettings(rsi_period=0).validate()
    with pytest.raises(ValueError, match="sma_short must be less than sma_long"):
        ReplaySettings(sma_short=50, sma_long=50).validate()
    with pytest.raises(ValueError, match="entry score and trade amounts"):
        ReplaySettings(trade_amount=0).validate()
    with pytest.raises(ValueError, match="risk_pct must be in the range"):
        ReplaySettings(risk_pct=1.5).validate()
    with pytest.raises(ValueError, match="max_open_trades must be positive"):
        ReplaySettings(max_open_trades=0).validate()
    with pytest.raises(ValueError, match="cash_reserve_pct must be in the range"):
        ReplaySettings(cash_reserve_pct=1.0).validate()
    with pytest.raises(ValueError, match="stop_loss_pct and take_profit_pct"):
        ReplaySettings(stop_loss_pct=1.0).validate()
    with pytest.raises(ValueError, match="hold time and timeframe"):
        ReplaySettings(timeframe_seconds=0).validate()
    with pytest.raises(ValueError, match="min_volume_base must be non-negative"):
        ReplaySettings(min_volume_base=-1).validate()
    with pytest.raises(ValueError, match="recent PnL guard window"):
        ReplaySettings(recent_pnl_guard_min_trades=0).validate()
