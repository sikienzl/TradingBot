import csv
from datetime import UTC, datetime, timedelta

import pytest

from scripts.audit_public_market_data import audit_market_data, main
from src.public_market_recorder import CANDLE_FIELDS, TICKER_FIELDS

NOW = datetime(2026, 12, 5, 12, 5, 30, tzinfo=UTC)


def _write_rows(path, fields, rows):
    with path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def _ticker(stamp, *, exchange_timestamp="", bid="1", ask="1.1"):
    return {
        "observed_at_utc": stamp,
        "exchange_timestamp_utc": exchange_timestamp,
        "symbol": "ADA/EUR",
        "bid": bid,
        "ask": ask,
        "last": "1.05",
        "base_volume": "10",
        "quote_volume": "10.5",
    }


def _candle(stamp, *, close="1.05"):
    return {
        "timestamp_utc": stamp,
        "symbol": "ADA/EUR",
        "open": "1",
        "high": "1.1",
        "low": "0.9",
        "close": close,
        "volume": "10",
    }


def _dataset(tmp_path, *, tickers=None, candles=None):
    _write_rows(
        tmp_path / "tickers.csv",
        TICKER_FIELDS,
        tickers
        if tickers is not None
        else [
            _ticker("2026-12-05T12:05:00+00:00"),
            _ticker("2026-12-05T12:05:10+00:00"),
        ],
    )
    _write_rows(
        tmp_path / "candles_1m.csv",
        CANDLE_FIELDS,
        candles
        if candles is not None
        else [
            _candle("2026-12-05T12:03:00+00:00"),
            _candle("2026-12-05T12:04:00+00:00"),
        ],
    )


def test_clean_data_reports_known_missing_exchange_time_as_warning(tmp_path):
    _dataset(tmp_path)

    report = audit_market_data(
        tmp_path,
        symbols=("ADA/EUR",),
        now=NOW,
    )

    assert report["status"] == "warning"
    assert report["summary"] == {
        "error_count": 0,
        "warning_count": 1,
        "ticker_rows": 2,
        "candle_rows": 2,
    }
    assert report["tickers"]["ADA/EUR"]["latest_age_seconds"] == 20.0
    assert report["tickers"]["ADA/EUR"]["missing_exchange_timestamp_rows"] == 2
    assert report["candles_1m"]["ADA/EUR"]["missing_minutes"] == 0
    assert "not an exchange timestamp" in report["warnings"][0]


def test_audit_finds_candle_gap_and_duplicate_ticker_observation(tmp_path):
    _dataset(
        tmp_path,
        tickers=[
            _ticker("2026-12-05T12:05:00+00:00"),
            _ticker("2026-12-05T12:05:00+00:00"),
        ],
        candles=[
            _candle("2026-12-05T12:02:00+00:00"),
            _candle("2026-12-05T12:04:00+00:00"),
        ],
    )

    report = audit_market_data(tmp_path, symbols=("ADA/EUR",), now=NOW)

    assert report["status"] == "error"
    assert report["tickers"]["ADA/EUR"]["duplicate_or_out_of_order_intervals"] == 1
    assert report["candles_1m"]["ADA/EUR"]["missing_minutes"] == 1
    assert any("missing minute(s)" in error for error in report["errors"])
    assert any("duplicate or out-of-order interval(s)" in error for error in report["errors"])


def test_audit_finds_stale_ticker_and_invalid_quote(tmp_path):
    _dataset(
        tmp_path,
        tickers=[
            _ticker("2026-12-05T12:00:00+00:00", bid="2", ask="1"),
            _ticker("2026-12-05T12:00:10+00:00", bid="2", ask="1"),
        ],
        candles=[_candle("2026-12-05T12:04:00+00:00")],
    )

    report = audit_market_data(tmp_path, symbols=("ADA/EUR",), now=NOW)

    assert report["status"] == "error"
    assert report["tickers"]["ADA/EUR"]["invalid_rows"] == 2
    assert any("latest row" in error and "old" in error for error in report["errors"])


def test_audit_reports_missing_expected_symbol(tmp_path):
    _dataset(tmp_path)

    report = audit_market_data(
        tmp_path,
        symbols=("ADA/EUR", "ETH/EUR"),
        now=NOW,
    )

    assert any("no rows for ETH/EUR" in error for error in report["errors"])


def test_audit_rejects_naive_and_non_utc_timestamps(tmp_path):
    _dataset(
        tmp_path,
        tickers=[
            _ticker("2026-12-05T12:05:00"),
            _ticker("2026-12-05T12:05:10+01:00"),
        ],
        candles=[_candle("2026-12-05T12:04:00+00:00")],
    )

    report = audit_market_data(tmp_path, symbols=("ADA/EUR",), now=NOW)

    assert report["tickers"]["ADA/EUR"]["invalid_rows"] == 2
    assert any("must include a UTC offset" in error for error in report["errors"])
    assert any("must use a UTC offset" in error for error in report["errors"])


def test_audit_reports_truncated_ticker_row_without_crashing(tmp_path):
    _dataset(
        tmp_path,
        tickers=[
            {
                **_ticker("2026-12-05T12:05:00+00:00"),
                "exchange_timestamp_utc": None,
                "ask": None,
            }
        ],
        candles=[_candle("2026-12-05T12:04:00+00:00")],
    )

    report = audit_market_data(tmp_path, symbols=("ADA/EUR",), now=NOW)

    assert report["status"] == "error"
    assert report["tickers"]["ADA/EUR"]["invalid_rows"] == 1
    assert report["summary"]["error_count"] > 0


def test_audit_detects_long_ticker_intervals_as_warning(tmp_path):
    _dataset(
        tmp_path,
        tickers=[
            _ticker("2026-12-05T12:04:00+00:00"),
            _ticker("2026-12-05T12:05:10+00:00"),
        ],
    )

    report = audit_market_data(
        tmp_path,
        symbols=("ADA/EUR",),
        now=NOW,
        ticker_gap_warning_seconds=60,
    )

    assert report["status"] == "warning"
    assert report["tickers"]["ADA/EUR"]["intervals_over_warning_threshold"] == 1
    assert report["tickers"]["ADA/EUR"]["max_interval_seconds"] == 70.0


def test_cli_fail_on_warnings_is_opt_in(tmp_path, capsys):
    now = datetime.now(UTC)
    last_observation = now.replace(microsecond=0) - timedelta(seconds=10)
    previous_observation = last_observation - timedelta(seconds=10)
    last_closed_candle = now.replace(second=0, microsecond=0) - timedelta(minutes=1)
    previous_candle = last_closed_candle - timedelta(minutes=1)
    _dataset(
        tmp_path,
        tickers=[
            _ticker(previous_observation.isoformat()),
            _ticker(last_observation.isoformat()),
        ],
        candles=[
            _candle(previous_candle.isoformat()),
            _candle(last_closed_candle.isoformat()),
        ],
    )

    assert main(["--data-dir", str(tmp_path), "--symbols", "ADA/EUR"]) == 0
    output = capsys.readouterr().out
    assert '"read_only": true' in output
    assert '"status": "warning"' in output
    assert main(
        ["--data-dir", str(tmp_path), "--symbols", "ADA/EUR", "--fail-on-warnings"]
    ) == 1


@pytest.mark.parametrize("bad_value", [0, -1, float("inf"), float("nan")])
def test_audit_rejects_non_positive_thresholds(tmp_path, bad_value):
    with pytest.raises(ValueError, match="positive finite number"):
        audit_market_data(
            tmp_path,
            symbols=("ADA/EUR",),
            now=NOW,
            max_ticker_age_seconds=bad_value,
        )