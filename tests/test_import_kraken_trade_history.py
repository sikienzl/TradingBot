import csv
import hashlib
import json
from pathlib import Path

import pytest

from scripts.import_kraken_trade_history import (
    OHLCV_FIELDS,
    TradeSource,
    convert_trade_files,
    main,
    parse_trade_source,
)

TRADE_FIELDS = (
    "timestamp",
    "price",
    "volume",
    "type",
    "order_type",
    "misc",
    "trade_id",
)


def _write_trades(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=TRADE_FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def _trade(timestamp: str, price: str, volume: str, trade_id: str) -> dict[str, str]:
    return {
        "timestamp": timestamp,
        "price": price,
        "volume": volume,
        "type": "b",
        "order_type": "m",
        "misc": "",
        "trade_id": trade_id,
    }


def test_import_aggregates_trades_and_reports_unfilled_gap(tmp_path):
    source_path = tmp_path / "kraken-ada-eur.csv"
    _write_trades(
        source_path,
        [
            _trade("2024-01-01T00:01:05Z", "10.00", "2.5", "1"),
            _trade("2024-01-01T00:01:40Z", "12.00", "3.0", "2"),
            _trade("2024-01-01T00:04:05Z", "11.00", "1.25", "3"),
        ],
    )
    output_path = tmp_path / "historical.csv"

    manifest = convert_trade_files(
        [TradeSource("ADA/EUR", source_path)],
        output_path,
        timeframe_minutes=1,
    )

    with output_path.open(encoding="utf-8", newline="") as source:
        rows = list(csv.DictReader(source))
    assert tuple(rows[0]) == OHLCV_FIELDS
    assert rows == [
        {
            "timestamp": "2024-01-01T00:01:00+00:00",
            "coin": "ADA",
            "open": "10.00",
            "high": "12.00",
            "low": "10.00",
            "close": "12.00",
            "volume": "5.5",
        },
        {
            "timestamp": "2024-01-01T00:04:00+00:00",
            "coin": "ADA",
            "open": "11.00",
            "high": "11.00",
            "low": "11.00",
            "close": "11.00",
            "volume": "1.25",
        },
    ]
    assert manifest["gaps_are_filled"] is False
    assert manifest["sources"][0]["trade_count"] == 3
    assert manifest["sources"][0]["candle_count"] == 2
    assert manifest["sources"][0]["missing_bar_count"] == 2
    assert manifest["sources"][0]["largest_gap_bars"] == 2
    assert manifest["sources"][0]["timestamp_units_seen"] == ["iso8601"]
    assert manifest["sources"][0]["source_sha256"] == hashlib.sha256(
        source_path.read_bytes()
    ).hexdigest()
    assert manifest["output_sha256"] == hashlib.sha256(output_path.read_bytes()).hexdigest()
    saved_manifest = json.loads(
        Path(f"{output_path}.manifest.json").read_text(encoding="utf-8")
    )
    assert saved_manifest == manifest


@pytest.mark.parametrize(
    ("raw_timestamp", "expected_unit"),
    [
        ("1704067260", "seconds"),
        ("1704067260000", "milliseconds"),
        ("1704067260000000", "microseconds"),
        ("1704067260000000000", "nanoseconds"),
    ],
)
def test_auto_detects_epoch_timestamp_units(tmp_path, raw_timestamp, expected_unit):
    source_path = tmp_path / "trades.csv"
    _write_trades(source_path, [_trade(raw_timestamp, "2", "1", "1")])
    output_path = tmp_path / "bars.csv"

    manifest = convert_trade_files(
        [TradeSource("ETH/EUR", source_path)],
        output_path,
        timeframe_minutes=1,
    )

    with output_path.open(encoding="utf-8", newline="") as source:
        rows = list(csv.DictReader(source))
    assert rows[0]["timestamp"] == "2024-01-01T00:01:00+00:00"
    assert manifest["sources"][0]["timestamp_units_seen"] == [expected_unit]


def test_rejects_out_of_order_trades_without_publishing_output(tmp_path):
    source_path = tmp_path / "trades.csv"
    _write_trades(
        source_path,
        [
            _trade("2024-01-01T00:02:00Z", "2", "1", "1"),
            _trade("2024-01-01T00:01:00Z", "1", "1", "2"),
        ],
    )
    output_path = tmp_path / "bars.csv"

    with pytest.raises(ValueError, match="not ordered"):
        convert_trade_files([TradeSource("ADA/EUR", source_path)], output_path)

    assert not output_path.exists()
    assert not Path(f"{output_path}.manifest.json").exists()
    assert sorted(path.name for path in tmp_path.iterdir()) == ["trades.csv"]


def test_refuses_to_overwrite_and_rejects_mixed_quote_currencies(tmp_path):
    source_path = tmp_path / "trades.csv"
    _write_trades(source_path, [_trade("2024-01-01T00:00:00Z", "2", "1", "1")])
    output_path = tmp_path / "bars.csv"
    output_path.write_text("keep this\n", encoding="utf-8")

    with pytest.raises(FileExistsError):
        convert_trade_files([TradeSource("ADA/EUR", source_path)], output_path)

    with pytest.raises(ValueError, match="same quote currency"):
        convert_trade_files(
            [
                TradeSource("ADA/EUR", source_path),
                TradeSource("ETH/USD", source_path),
            ],
            tmp_path / "other.csv",
        )
    assert output_path.read_text(encoding="utf-8") == "keep this\n"


def test_parse_trade_source_requires_explicit_market_mapping():
    source = parse_trade_source("ada/eur=~/archive/ada.csv")

    assert source.pair == "ADA/EUR"
    assert source.base == "ADA"
    assert source.quote == "EUR"
    assert source.path == Path("~/archive/ada.csv").expanduser()

    with pytest.raises(ValueError, match="PAIR=CSV_PATH"):
        parse_trade_source("~/archive/ada.csv")


def test_cli_imports_local_source_and_prints_manifest(tmp_path, capsys):
    source_path = tmp_path / "trades.csv"
    _write_trades(source_path, [_trade("1704067260", "2", "1", "1")])
    output_path = tmp_path / "bars.csv"

    result = main(
        [
            "--trade-csv",
            f"ADA/EUR={source_path}",
            "--output",
            str(output_path),
            "--timeframe-minutes",
            "1",
        ]
    )

    printed_manifest = json.loads(capsys.readouterr().out)
    assert result == 0
    assert printed_manifest["output_file"] == output_path.name
    assert output_path.is_file()
    assert Path(f"{output_path}.manifest.json").is_file()