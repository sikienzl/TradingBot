"""Tests for the read-only market structure report."""

import io
import json
import math

import pandas as pd

from scripts import market_structure_report as report_script

HEADER = "timestamp,coin,open,high,low,close,volume\n"


def _candles(n=200, coin="ETH/EUR", start="2026-01-01T00:00:00+00:00", drift=0.002):
    lines = []
    price = 100.0
    step = pd.Timedelta(hours=1)
    base = pd.Timestamp(start)
    for index in range(n):
        # Alternating up/down with a mild upward drift keeps every estimator fed.
        price *= 1.0 + (drift if index % 2 == 0 else -drift / 2.0)
        high = price * 1.01
        low = price * 0.99
        open_ = (high + low) / 2.0
        lines.append(
            f"{(base + index * step).isoformat()},{coin},{open_:.6f},{high:.6f},"
            f"{low:.6f},{price:.6f},{1000.0 + index}\n"
        )
    return "".join(lines)


def _csv(tmp_path, *blocks):
    path = tmp_path / "training_data.csv"
    path.write_text(HEADER + "".join(blocks), encoding="utf-8")
    return path


def test_measure_coin_reports_every_estimator_for_both_scopes():
    frame = pd.read_csv(io.StringIO(HEADER + _candles()), parse_dates=["timestamp"])
    measured = report_script.measure_coin(frame, window=50)
    assert measured["bars"] == 200
    assert measured["recent_bars"] == 50
    for scope in ("full", "recent"):
        block = measured[scope]
        for key in (
            "ewma",
            "parkinson",
            "garman_klass",
            "hurst_exponent",
            "variance_ratio",
            "sign_entropy_bits",
            "return_entropy",
        ):
            assert block[key] is not None, (scope, key)
            assert math.isfinite(block[key])
        assert block["regime"] in {"trending", "mean_reverting", "random_walk", "unknown"}


def test_missing_columns_fail_closed_instead_of_reading_zero():
    frame = pd.DataFrame({"close": [100.0, 101.0, 102.0, 103.0]})
    measured = report_script.measure_coin(frame, window=None)
    block = measured["full"]
    assert block["parkinson"] is None
    assert block["garman_klass"] is None
    assert block["hurst_exponent"] is None
    assert block["regime"] == "unknown"


def test_non_finite_series_is_treated_as_missing():
    frame = pd.DataFrame({"close": [100.0, float("nan"), 102.0]})
    assert report_script._finite_series(frame, "close") is None
    assert report_script._finite_series(frame, "absent") is None


def test_build_report_counts_regimes_and_keeps_the_file_untouched(tmp_path, capsys):
    path = _csv(tmp_path, _candles(120), _candles(120, coin="SOL/EUR"))
    before = path.read_bytes()
    assert report_script.main([str(path), "--window", "40", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert path.read_bytes() == before
    assert payload["read_only"] is True
    assert payload["rows"] == 240
    assert payload["coins"] == 2
    assert set(payload["per_coin"]) == {"ETH/EUR", "SOL/EUR"}
    assert sum(payload["regime_counts_recent"].values()) == 2
    assert payload["source_sha256"]
    assert payload["notes"]


def test_text_report_lists_both_scopes_and_the_caveats(tmp_path, capsys):
    path = _csv(tmp_path, _candles())
    assert report_script.main([str(path), "--window", "60"]) == 0
    out = capsys.readouterr().out
    assert "rows                 : 200" in out
    assert "ETH/EUR" in out
    assert "full history" in out
    assert "last 60" in out
    assert "hurst=" in out
    assert "note: Rescaled-range Hurst is biased upward" in out


def test_tuned_hurst_thresholds_are_reported_separately(tmp_path, capsys):
    path = _csv(tmp_path, _candles())
    code = report_script.main(
        [str(path), "--hurst-trend", "9", "--hurst-revert", "-9", "--json"]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    full = payload["per_coin"]["ETH/EUR"]["full"]
    assert full["regime_tuned"] == "random_walk"
    assert "regime_tuned" not in payload["per_coin"]["ETH/EUR"]["recent"]


def test_window_below_two_bars_is_rejected(tmp_path, capsys):
    path = _csv(tmp_path, _candles(20))
    assert report_script.main([str(path), "--window", "1"]) == report_script.EXIT_READ_ERROR
    assert "must be at least 2" in capsys.readouterr().err


def test_missing_file_is_reported_not_raised(tmp_path, capsys):
    missing = tmp_path / "nope.csv"
    assert report_script.main([str(missing)]) == report_script.EXIT_READ_ERROR
    assert "not found" in capsys.readouterr().err


def test_unreadable_training_data_is_reported_not_raised(tmp_path, capsys):
    path = tmp_path / "bad.csv"
    path.write_text(HEADER + "not-a-timestamp,ETH/EUR,1,2,0.5,1,10\n", encoding="utf-8")
    assert report_script.main([str(path)]) == report_script.EXIT_READ_ERROR
    assert "cannot read training data" in capsys.readouterr().err
