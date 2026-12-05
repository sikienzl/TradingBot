"""Tests for the walk-forward backtest script."""

import math

import numpy as np
import pandas as pd
import pytest

from scripts import walk_forward_backtest as wf
from src.historical_backtest import ReplaySettings


def _frame(days=120, drift=-0.0005, coins=("ETH", "SOL")):
    index = pd.date_range("2025-01-01", periods=days * 24, freq="h", tz="UTC")
    rows = []
    for coin_number, coin in enumerate(coins):
        steps = np.arange(len(index))
        price = 100.0 * np.exp(drift * steps) * (1.0 + 0.01 * np.sin(steps / 7.0 + coin_number))
        for stamp, p in zip(index, price, strict=True):
            close = p * 1.0001
            rows.append(
                {
                    "timestamp": stamp,
                    "coin": coin,
                    "open": p,
                    "high": max(p, close) * 1.001,
                    "low": min(p, close) * 0.999,
                    "close": close,
                    "volume": 1_000_000.0,
                }
            )
    return pd.DataFrame(rows)


def _csv(tmp_path, **kwargs):
    path = tmp_path / "ohlcv.csv"
    _frame(**kwargs).to_csv(path, index=False)
    return path


def test_build_folds_rolls_by_test_window_and_never_overlaps_test_into_train():
    first = pd.Timestamp("2025-01-01", tz="UTC")
    last = pd.Timestamp("2025-06-01", tz="UTC")
    folds = wf.build_folds(first, last, train_days=60, test_days=30)
    assert len(folds) == 3
    for train_start, train_end, test_start, test_end in folds:
        assert train_end == test_start
        assert train_start < train_end < test_end <= last
        assert test_end - test_start == pd.Timedelta(days=30)
    assert folds[1][0] - folds[0][0] == pd.Timedelta(days=30)
    assert wf.build_folds(first, first + pd.Timedelta(days=80), 60, 30) == []
    with pytest.raises(ValueError, match="positive"):
        wf.build_folds(first, last, 0, 30)


def test_parameter_grid_covers_the_product_and_keeps_other_settings():
    base = ReplaySettings(fee_rate=0.004)
    grid = wf.parameter_grid(base, (60, 70), (3600, 7200, 86400))
    assert len(grid) == 6
    assert {(s.min_entry_score, s.max_hold_seconds) for s in grid} == {
        (60, 3600), (60, 7200), (60, 86400), (70, 3600), (70, 7200), (70, 86400),
    }
    assert all(s.fee_rate == 0.004 for s in grid)


def test_closed_trade_returns_pairs_buys_with_sells_net_of_entry_fee():
    trades = [
        {"action": "buy", "coin": "ETH", "price": 100.0, "amount_coin": 1.0, "pnl_base": 0.0},
        {"action": "sell", "coin": "SOL", "price": 5.0, "amount_coin": 1.0, "pnl_base": 1.0},
        {"action": "sell", "coin": "ETH", "price": 110.0, "amount_coin": 1.0, "pnl_base": 9.8},
    ]
    assert wf.closed_trade_returns(trades, fee_rate=0.002) == pytest.approx([9.8 / 100.2])


def test_buy_and_hold_uses_first_open_and_last_close_per_coin():
    frame = _frame(days=3, drift=0.0, coins=("ETH",))
    start, end = frame["timestamp"].min(), frame["timestamp"].max() + pd.Timedelta(hours=1)
    expected = frame["close"].iloc[-1] / frame["open"].iloc[0] - 1.0
    assert wf.buy_and_hold_return(frame, start, end) == pytest.approx(expected)
    assert wf.buy_and_hold_return(frame, end, end + pd.Timedelta(days=1)) == 0.0


def test_losing_in_sample_picks_stand_aside_and_trade_nothing_out_of_sample(tmp_path):
    data = wf.load_ohlcv(_csv(tmp_path, drift=-0.002), ReplaySettings())
    result = wf.run_walk_forward(
        data, ReplaySettings(), train_days=40, test_days=20, scores=(60,), holds=(3600,)
    )
    assert result["folds_traded"] == 0
    assert result["oos_return_compounded"] == 0.0
    assert all(row["chosen"] is None and row["oos_trades"] == 0 for row in result["folds"])
    assert result["oos_trade_statistics"]["edge_supported"] is False
    assert "stand aside" in wf.format_report(result)


def test_training_runs_never_see_the_test_window(monkeypatch):
    calls = []
    first = pd.Timestamp("2025-01-01", tz="UTC")
    index = pd.date_range(first, periods=24 * 100, freq="h")
    data = pd.DataFrame(
        {"timestamp": index, "coin": "ETH", "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0}
    )

    def fake_run(window, settings, **kwargs):
        calls.append((settings.min_entry_score, kwargs))
        if "start_time" in kwargs:
            return {"pnl": 1.0, "return_pct": 5.0, "closed_trades": 2, "trades": []}
        return {"pnl": float(settings.min_entry_score - 59)}

    monkeypatch.setattr(wf, "_run", fake_run)
    base = ReplaySettings()
    result = wf.run_walk_forward(
        data, base, train_days=40, test_days=20, scores=(60, 70), holds=(3600,)
    )
    train_calls = [kw for _, kw in calls if "start_time" not in kw]
    oos_calls = [(score, kw) for score, kw in calls if "start_time" in kw]
    assert len(oos_calls) == len(result["folds"]) == 2
    for row, (score, kw) in zip(result["folds"], oos_calls, strict=True):
        test_start = pd.Timestamp(row["test_start"])
        assert score == 70  # best in-sample pnl
        assert kw["start_time"] == test_start
        assert kw["end_time"] < pd.Timestamp(row["test_end"])
    # Per fold: two training runs (one per grid entry), then the out-of-sample run.
    for number, row in enumerate(result["folds"]):
        fold_calls = calls[number * 3 : number * 3 + 3]
        for _, kw in fold_calls[:2]:
            assert "start_time" not in kw
            assert kw["end_time"] < pd.Timestamp(row["test_start"])
    assert len(train_calls) == 4
    assert result["oos_return_compounded"] == pytest.approx(1.05**2 - 1.0)
    assert result["folds_traded"] == 2


def test_failing_replay_window_counts_as_no_pick(monkeypatch):
    index = pd.date_range("2025-01-01", periods=24 * 100, freq="h", tz="UTC")
    data = pd.DataFrame(
        {"timestamp": index, "coin": "ETH", "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0}
    )
    monkeypatch.setattr(wf, "_run", lambda *a, **k: None)
    result = wf.run_walk_forward(
        data, ReplaySettings(), train_days=40, test_days=20, scores=(60,), holds=(3600,)
    )
    assert result["folds_traded"] == 0
    assert all(row["in_sample_pnl"] is None for row in result["folds"])
    assert not math.isnan(result["oos_return_compounded"])


def test_too_short_data_is_an_error(tmp_path):
    data = wf.load_ohlcv(_csv(tmp_path, days=30), ReplaySettings())
    with pytest.raises(ValueError, match="too short"):
        wf.run_walk_forward(data, ReplaySettings(), train_days=40, test_days=20)


def test_main_reports_and_validates(tmp_path, capsys):
    path = _csv(tmp_path, drift=-0.002)
    args = ["--file", str(path), "--train-days", "40", "--test-days", "20",
            "--scores", "60", "--holds-seconds", "3600"]
    assert wf.main(args) == 0
    assert "folds traded         : 0 / 3" in capsys.readouterr().out
    assert wf.main([*args, "--json"]) == 0
    assert '"folds_traded": 0' in capsys.readouterr().out
    assert wf.main(["--file", str(tmp_path / "missing.csv")]) == 2
    assert wf.main([*args[:-2], "--holds-seconds", ""]) == 2
    assert "error:" in capsys.readouterr().err
