import json

import ccxt

from scripts.fetch_historical_ohlcv import (
    fetch_symbol_history,
    main,
    parse_utc,
)


class PagingExchange:
    def __init__(self):
        self.calls = []

    def fetch_ohlcv(self, symbol, timeframe, since, limit):
        self.calls.append((symbol, timeframe, since, limit))
        if len(self.calls) == 1:
            return [
                [1704067200000, 100.0, 101.0, 99.0, 100.5, 10.0],
                [1704070800000, 101.0, 102.0, 100.0, 101.5, 11.0],
                [1704074400000, 102.0, 103.0, 101.0, 102.5, 12.0],
            ]
        return [
            [1704074400000, 102.0, 103.0, 101.0, 102.5, 12.0],
            [1704078000000, 103.0, 104.0, 102.0, 103.5, 13.0],
        ]


def test_fetch_symbol_history_paginates_and_deduplicates():
    exchange = PagingExchange()
    frame = fetch_symbol_history(
        exchange,
        "ETH/EUR",
        timeframe="1h",
        start=parse_utc("2024-01-01T00:00:00Z"),
        end=parse_utc("2024-01-01T03:00:00Z"),
        limit=720,
        retries=1,
    )

    assert len(frame) == 4
    assert frame["timestamp"].tolist() == [
        "2024-01-01T00:00:00+00:00",
        "2024-01-01T01:00:00+00:00",
        "2024-01-01T02:00:00+00:00",
        "2024-01-01T03:00:00+00:00",
    ]
    assert len(exchange.calls) == 2


def test_fetch_symbol_history_retries_network_error(monkeypatch):
    monkeypatch.setattr("scripts.fetch_historical_ohlcv.time.sleep", lambda _seconds: None)

    class FlakyExchange:
        def __init__(self):
            self.calls = 0

        def fetch_ohlcv(self, *_args, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                raise ccxt.NetworkError("offline")
            return []

    exchange = FlakyExchange()
    frame = fetch_symbol_history(
        exchange,
        "ETH/EUR",
        timeframe="1h",
        start=parse_utc("2024-01-01T00:00:00Z"),
        end=parse_utc("2024-01-01T01:00:00Z"),
        retries=2,
    )

    assert exchange.calls == 2
    assert frame.empty


def test_fetch_history_cli_writes_manifest(tmp_path, monkeypatch, capsys):
    class EmptyExchange:
        def load_markets(self):
            return None

        def fetch_ohlcv(self, *_args, **_kwargs):
            return []

    monkeypatch.setattr("scripts.fetch_historical_ohlcv.ccxt.kraken", lambda _config: EmptyExchange())

    exit_code = main([
        "--symbol", "ETH/EUR",
        "--symbol", "SOL/EUR",
        "--timeframe", "1h",
        "--start", "2024-01-01T00:00:00Z",
        "--end", "2024-01-01T01:00:00Z",
        "--output-dir", str(tmp_path),
    ])

    assert exit_code == 0
    assert (tmp_path / "candles.csv").is_file()
    manifest = json.loads((tmp_path / "historical_manifest.json").read_text())
    assert manifest["rows"] == 0
    assert manifest["symbols"] == ["ETH/EUR", "SOL/EUR"]
    assert '"snapshot_sha256"' in capsys.readouterr().out


def test_fetch_symbol_history_rejects_invalid_range():
    try:
        fetch_symbol_history(
            object(),
            "ETH/EUR",
            timeframe="1h",
            start=parse_utc("2024-01-02T00:00:00Z"),
            end=parse_utc("2024-01-01T00:00:00Z"),
        )
    except ValueError as exc:
        assert "end must not be before start" in str(exc)
    else:
        raise AssertionError("invalid range was accepted")
