"""Convert local Kraken public trade CSVs into replay-compatible OHLCV data.

This utility is deliberately offline: it reads user-supplied CSV files and
never downloads data or connects to an exchange. Missing trading intervals are
left absent and counted in the manifest instead of being silently filled.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

TRADE_REQUIRED_FIELDS = ("timestamp", "price", "volume")
OHLCV_FIELDS = ("timestamp", "coin", "open", "high", "low", "close", "volume")
TIMESTAMP_UNITS = {
    "seconds": Decimal(1),
    "milliseconds": Decimal(1_000),
    "microseconds": Decimal(1_000_000),
    "nanoseconds": Decimal(1_000_000_000),
}


@dataclass(frozen=True)
class TradeSource:
    pair: str
    path: Path

    @property
    def base(self) -> str:
        return self.pair.split("/", 1)[0]

    @property
    def quote(self) -> str:
        return self.pair.split("/", 1)[1]


def parse_trade_source(value: str) -> TradeSource:
    pair, separator, path = value.partition("=")
    if not separator or not path:
        raise ValueError("trade source must use PAIR=CSV_PATH, for example ADA/EUR=ada.csv")
    normalized_pair = pair.strip().upper()
    parts = normalized_pair.split("/")
    if len(parts) != 2 or not all(parts):
        raise ValueError(f"invalid market pair {pair!r}; expected BASE/QUOTE")
    return TradeSource(normalized_pair, Path(path).expanduser())


def _parse_timestamp(value: str, unit: str) -> tuple[Decimal, str]:
    text = value.strip()
    try:
        numeric = Decimal(text)
    except InvalidOperation:
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"invalid trade timestamp {value!r}") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("ISO trade timestamps must include a UTC offset")
        return Decimal(str(parsed.timestamp())), "iso8601"

    if not numeric.is_finite():
        raise ValueError(f"non-finite trade timestamp {value!r}")
    selected_unit = unit
    if selected_unit == "auto":
        magnitude = abs(numeric)
        if magnitude >= Decimal("1e17"):
            selected_unit = "nanoseconds"
        elif magnitude >= Decimal("1e14"):
            selected_unit = "microseconds"
        elif magnitude >= Decimal("1e11"):
            selected_unit = "milliseconds"
        else:
            selected_unit = "seconds"
    seconds = numeric / TIMESTAMP_UNITS[selected_unit]
    try:
        datetime.fromtimestamp(float(seconds), UTC)
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError(f"trade timestamp is out of range: {value!r}") from exc
    return seconds, selected_unit


def _decimal(value: str, field: str, *, positive: bool = False) -> Decimal:
    try:
        result = Decimal(value.strip())
    except (InvalidOperation, AttributeError) as exc:
        raise ValueError(f"invalid {field} value {value!r}") from exc
    if not result.is_finite() or (positive and result <= 0):
        raise ValueError(f"invalid {field} value {value!r}")
    return result


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _timestamp_text(epoch_seconds: int) -> str:
    return datetime.fromtimestamp(epoch_seconds, UTC).isoformat()


def _write_bar(
    writer: csv.DictWriter,
    source: TradeSource,
    bucket: int,
    open_price: Decimal,
    high: Decimal,
    low: Decimal,
    close: Decimal,
    volume: Decimal,
) -> None:
    writer.writerow(
        {
            "timestamp": _timestamp_text(bucket),
            "coin": source.base,
            "open": format(open_price, "f"),
            "high": format(high, "f"),
            "low": format(low, "f"),
            "close": format(close, "f"),
            "volume": format(volume, "f"),
        }
    )


def _parse_trade_row(
    row: dict[str, str],
    line_number: int,
    source: TradeSource,
    timestamp_unit: str,
) -> tuple[Decimal, Decimal, Decimal, str]:
    if None in row or any(row.get(field) is None for field in TRADE_REQUIRED_FIELDS):
        raise ValueError(f"{source.path.name}:{line_number}: malformed trade CSV row")
    timestamp, detected_unit = _parse_timestamp(row["timestamp"], timestamp_unit)
    price = _decimal(row["price"], "price", positive=True)
    trade_volume = _decimal(row["volume"], "volume")
    if trade_volume < 0:
        raise ValueError(f"{source.path.name}:{line_number}: negative volume")
    return timestamp, price, trade_volume, detected_unit


def _convert_source(
    source: TradeSource,
    writer: csv.DictWriter,
    timeframe_seconds: int,
    timestamp_unit: str,
) -> dict[str, Any]:
    if not source.path.is_file():
        raise FileNotFoundError(f"trade CSV not found: {source.path}")

    stats: dict[str, Any] = {
        "pair": source.pair,
        "source_file": source.path.name,
        "source_size_bytes": source.path.stat().st_size,
        "source_sha256": None,
        "trade_count": 0,
        "candle_count": 0,
        "missing_bar_count": 0,
        "gap_count": 0,
        "largest_gap_bars": 0,
        "first_trade_utc": None,
        "last_trade_utc": None,
        "timestamp_units_seen": set(),
    }
    bucket: int | None = None
    open_price = high = low = close = volume = Decimal(0)
    previous_timestamp: Decimal | None = None

    with source.path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing_fields = set(TRADE_REQUIRED_FIELDS).difference(reader.fieldnames or ())
        if missing_fields:
            raise ValueError(
                f"{source.path.name} is missing columns: {', '.join(sorted(missing_fields))}"
            )

        for line_number, row in enumerate(reader, start=2):
            trade_timestamp, price, trade_volume, detected_unit = _parse_trade_row(
                row, line_number, source, timestamp_unit
            )
            if previous_timestamp is not None and trade_timestamp < previous_timestamp:
                raise ValueError(
                    f"{source.path.name}:{line_number}: trade timestamps are not ordered"
                )

            trade_bucket = int(trade_timestamp // timeframe_seconds) * timeframe_seconds
            if bucket is None:
                bucket = trade_bucket
                open_price = high = low = close = price
                volume = trade_volume
                stats["first_trade_utc"] = _timestamp_text(int(trade_timestamp))
            elif trade_bucket == bucket:
                high = max(high, price)
                low = min(low, price)
                close = price
                volume += trade_volume
            else:
                _write_bar(writer, source, bucket, open_price, high, low, close, volume)
                stats["candle_count"] += 1
                gap_bars = (trade_bucket - bucket) // timeframe_seconds - 1
                if gap_bars > 0:
                    stats["gap_count"] += 1
                    stats["missing_bar_count"] += gap_bars
                    stats["largest_gap_bars"] = max(stats["largest_gap_bars"], gap_bars)
                bucket = trade_bucket
                open_price = high = low = close = price
                volume = trade_volume

            previous_timestamp = trade_timestamp
            stats["last_trade_utc"] = _timestamp_text(int(trade_timestamp))
            stats["trade_count"] += 1
            stats["timestamp_units_seen"].add(detected_unit)

    if bucket is None:
        raise ValueError(f"{source.path.name} contains no trades")
    _write_bar(writer, source, bucket, open_price, high, low, close, volume)
    stats["candle_count"] += 1
    stats["source_sha256"] = _sha256_file(source.path)
    stats["timestamp_units_seen"] = sorted(stats["timestamp_units_seen"])
    return stats


def _write_json_temp(path: Path, payload: dict[str, Any]) -> Path:
    with tempfile.NamedTemporaryFile(
        "w", dir=path.parent, suffix=".tmp", delete=False, encoding="utf-8"
    ) as handle:
        temporary = Path(handle.name)
        json.dump(payload, handle, ensure_ascii=True, indent=2, allow_nan=False)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    return temporary


def _validate_sources(sources: list[TradeSource]) -> str:
    if not sources:
        raise ValueError("at least one trade CSV source is required")
    pairs = [source.pair for source in sources]
    bases = [source.base for source in sources]
    quotes = {source.quote for source in sources}
    if len(set(pairs)) != len(pairs) or len(set(bases)) != len(bases):
        raise ValueError("source pairs and base assets must be unique")
    if len(quotes) != 1:
        raise ValueError("all input markets must use the same quote currency")
    return next(iter(quotes))


def _resolve_output_paths(
    sources: list[TradeSource],
    output_path: Path,
    overwrite: bool,
) -> tuple[Path, Path]:
    output_path = output_path.expanduser().absolute()
    manifest_path = Path(f"{output_path}.manifest.json")
    if not output_path.parent.is_dir():
        raise ValueError(f"output directory does not exist: {output_path.parent}")
    input_paths = {source.path.expanduser().resolve() for source in sources}
    if output_path.resolve() in input_paths or manifest_path.resolve() in input_paths:
        raise ValueError("output paths must not overwrite an input trade CSV")
    if not overwrite and (output_path.exists() or manifest_path.exists()):
        raise FileExistsError("output CSV or manifest exists; pass overwrite=True to replace")
    return output_path, manifest_path


def _write_output_temp(
    output_path: Path,
    sources: list[TradeSource],
    timeframe_seconds: int,
    timestamp_unit: str,
) -> tuple[Path, list[dict[str, Any]]]:
    output_temp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", dir=output_path.parent, suffix=".tmp", delete=False,
            encoding="utf-8", newline="",
        ) as handle:
            output_temp = Path(handle.name)
            writer = csv.DictWriter(handle, fieldnames=OHLCV_FIELDS)
            writer.writeheader()
            source_reports = [
                _convert_source(source, writer, timeframe_seconds, timestamp_unit)
                for source in sources
            ]
            handle.flush()
            os.fsync(handle.fileno())
        return output_temp, source_reports
    except BaseException:
        if output_temp is not None:
            output_temp.unlink(missing_ok=True)
        raise


def convert_trade_files(
    sources: list[TradeSource],
    output_path: Path,
    *,
    timeframe_minutes: int = 60,
    timestamp_unit: str = "auto",
    overwrite: bool = False,
) -> dict[str, Any]:
    """Aggregate local trades into sparse OHLCV bars and write a provenance manifest."""
    if timeframe_minutes <= 0:
        raise ValueError("timeframe_minutes must be positive")
    if timestamp_unit not in {*TIMESTAMP_UNITS, "auto"}:
        raise ValueError("unsupported timestamp unit")
    quote_currency = _validate_sources(sources)
    output_path, manifest_path = _resolve_output_paths(
        sources, output_path, overwrite
    )

    timeframe_seconds = timeframe_minutes * 60
    output_temp: Path | None = None
    manifest_temp: Path | None = None
    try:
        output_temp, source_reports = _write_output_temp(
            output_path, sources, timeframe_seconds, timestamp_unit
        )

        manifest = {
            "schema_version": 1,
            "source": "Kraken public trade history CSV",
            "generated_at_utc": datetime.now(UTC).isoformat(),
            "timeframe_minutes": timeframe_minutes,
            "quote_currency": quote_currency,
            "output_file": output_path.name,
            "output_sha256": _sha256_file(output_temp),
            "output_columns": list(OHLCV_FIELDS),
            "gaps_are_filled": False,
            "sources": source_reports,
        }
        manifest_temp = _write_json_temp(manifest_path, manifest)
        os.replace(output_temp, output_path)
        output_temp = None
        os.replace(manifest_temp, manifest_path)
        manifest_temp = None
        return manifest
    finally:
        for temporary in (output_temp, manifest_temp):
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--trade-csv",
        action="append",
        required=True,
        metavar="PAIR=PATH",
        help="Local trade CSV and its explicit market mapping; repeat per pair",
    )
    parser.add_argument("--output", required=True, type=Path, help="Output OHLCV CSV")
    parser.add_argument("--timeframe-minutes", type=int, default=60)
    parser.add_argument(
        "--timestamp-unit",
        choices=("auto", *TIMESTAMP_UNITS),
        default="auto",
        help="Input timestamp unit; auto detects Unix s/ms/us/ns or ISO-8601",
    )
    parser.add_argument("--overwrite", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        sources = [parse_trade_source(value) for value in args.trade_csv]
        report = convert_trade_files(
            sources,
            args.output,
            timeframe_minutes=args.timeframe_minutes,
            timestamp_unit=args.timestamp_unit,
            overwrite=args.overwrite,
        )
    except (OSError, UnicodeError, csv.Error, ValueError) as exc:
        print(f"Kraken trade import failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, ensure_ascii=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())