"""Read-only quality audit for public market recorder CSV files.

The audit streams both CSVs and never writes to the data directory. Candle
timestamps are exchange candle starts; ticker observation timestamps are local
poll times. A missing exchange ticker timestamp is reported as a limitation,
not replaced with the local observation time.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from src.public_market_recorder import (
    CANDLE_FIELDS,
    CANDLE_TIMEFRAME_MS,
    DEFAULT_SYMBOLS,
    TICKER_FIELDS,
)

TICKER_NUMERIC_FIELDS = (
    "bid",
    "ask",
    "last",
    "base_volume",
    "quote_volume",
)
CANDLE_NUMERIC_FIELDS = ("open", "high", "low", "close", "volume")


def _utc_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must include a UTC offset")
    if parsed.utcoffset() != timedelta(0):
        raise ValueError("timestamp must use a UTC offset")
    return parsed.astimezone(UTC)


def _number(row: dict[str, str], field: str) -> float:
    value = float(row[field])
    if not math.isfinite(value):
        raise ValueError(f"{field} must be finite")
    return value


def _empty_ticker_state() -> dict[str, Any]:
    return {
        "rows": 0,
        "first_observed_at_utc": None,
        "last_observed_at_utc": None,
        "latest_age_seconds": None,
        "missing_exchange_timestamp_rows": 0,
        "invalid_rows": 0,
        "duplicate_or_out_of_order_intervals": 0,
        "intervals_over_warning_threshold": 0,
        "max_interval_seconds": 0.0,
        "_previous": None,
    }


def _empty_candle_state() -> dict[str, Any]:
    return {
        "rows": 0,
        "first_candle_utc": None,
        "last_candle_utc": None,
        "missing_minutes": 0,
        "duplicate_or_out_of_order_rows": 0,
        "misaligned_minute_rows": 0,
        "invalid_rows": 0,
        "_previous": None,
    }


def _read_csv(path: Path, expected_fields: tuple[str, ...]):
    source = path.open(encoding="utf-8", newline="")
    reader = csv.DictReader(source)
    if tuple(reader.fieldnames or ()) != expected_fields:
        source.close()
        raise ValueError(
            f"unexpected CSV header in {path.name}: {reader.fieldnames!r}"
        )
    return source, reader


def _validate_ticker_row(row: dict[str, str]) -> None:
    if None in row or any(row.get(field) is None for field in TICKER_FIELDS):
        raise ValueError("row does not match the CSV schema")
    values = {field: _number(row, field) for field in TICKER_NUMERIC_FIELDS}
    if (
        values["bid"] <= 0
        or values["ask"] < values["bid"]
        or values["last"] <= 0
        or values["base_volume"] < 0
        or values["quote_volume"] < 0
    ):
        raise ValueError("invalid prices, crossed quote, or negative volume")


def _record_ticker_time(
    state: dict[str, Any],
    observed: datetime,
    now: datetime,
    interval_warning_seconds: float,
) -> None:
    stamp = observed.timestamp()
    if state["first_observed_at_utc"] is None:
        state["first_observed_at_utc"] = observed.isoformat()
    previous = state["_previous"]
    if previous is not None:
        interval = stamp - previous
        if interval <= 0:
            state["duplicate_or_out_of_order_intervals"] += 1
        else:
            state["max_interval_seconds"] = max(state["max_interval_seconds"], interval)
            if interval > interval_warning_seconds:
                state["intervals_over_warning_threshold"] += 1
    state["_previous"] = stamp
    state["last_observed_at_utc"] = observed.isoformat()
    state["latest_age_seconds"] = round((now - observed).total_seconds(), 3)


def _audit_ticker_row(
    row: dict[str, str],
    line_number: int,
    state: dict[str, Any],
    now: datetime,
    interval_warning_seconds: float,
    errors: list[str],
) -> None:
    try:
        observed = _utc_datetime(row["observed_at_utc"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        state["invalid_rows"] += 1
        errors.append(f"tickers row {line_number}: invalid observation timestamp: {exc}")
        return
    _record_ticker_time(state, observed, now, interval_warning_seconds)

    exchange_timestamp = (row.get("exchange_timestamp_utc") or "").strip()
    if exchange_timestamp:
        try:
            _utc_datetime(exchange_timestamp)
        except ValueError as exc:
            state["invalid_rows"] += 1
            errors.append(
                f"tickers row {line_number}: invalid exchange timestamp: {exc}"
            )
    else:
        state["missing_exchange_timestamp_rows"] += 1

    try:
        _validate_ticker_row(row)
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        state["invalid_rows"] += 1
        errors.append(f"tickers row {line_number}: {exc}")


def _record_candle_timestamp(
    state: dict[str, Any],
    symbol: str,
    candle: datetime,
    line_number: int,
    errors: list[str],
) -> None:
    stamp = int(candle.timestamp() * 1000)
    if stamp % CANDLE_TIMEFRAME_MS:
        state["misaligned_minute_rows"] += 1
        errors.append(f"candles row {line_number}: timestamp is not minute-aligned")
    previous = state["_previous"]
    if previous is not None:
        delta = stamp - previous
        if delta <= 0:
            state["duplicate_or_out_of_order_rows"] += 1
            errors.append(f"candles row {line_number}: duplicate or out-of-order timestamp")
        elif delta > CANDLE_TIMEFRAME_MS:
            missing = delta // CANDLE_TIMEFRAME_MS - 1
            state["missing_minutes"] += missing
            errors.append(
                f"candles: {symbol} has {missing} missing minute(s) "
                f"before {candle.isoformat()}"
            )
    if state["first_candle_utc"] is None:
        state["first_candle_utc"] = candle.isoformat()
    state["last_candle_utc"] = candle.isoformat()
    state["_previous"] = stamp


def _validate_candle_row(row: dict[str, str]) -> datetime:
    if None in row or any(row.get(field) is None for field in CANDLE_FIELDS):
        raise ValueError("row does not match the CSV schema")
    candle = _utc_datetime(row["timestamp_utc"])
    values = {field: _number(row, field) for field in CANDLE_NUMERIC_FIELDS}
    invalid_prices = any(
        values[field] <= 0 for field in ("open", "high", "low", "close")
    )
    inconsistent_ohlc = (
        values["high"] < max(values["open"], values["close"], values["low"])
        or values["low"] > min(values["open"], values["close"], values["high"])
    )
    if invalid_prices or values["volume"] < 0 or inconsistent_ohlc:
        raise ValueError("invalid OHLC values or negative volume")
    return candle


def _age_error(label: str, symbol: str, age: float, limit: float) -> str | None:
    if age < 0:
        return f"{label}: latest row for {symbol} is {-age:.1f}s in the future"
    if age > limit:
        return f"{label}: latest row for {symbol} is {age:.1f}s old (limit {limit:.1f}s)"
    return None


def _audit_tickers(
    path: Path,
    symbols: tuple[str, ...],
    now: datetime,
    max_age_seconds: float,
    interval_warning_seconds: float,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    states = {symbol: _empty_ticker_state() for symbol in symbols}
    errors: list[str] = []
    try:
        source, reader = _read_csv(path, TICKER_FIELDS)
    except (OSError, UnicodeError, csv.Error, ValueError) as exc:
        return states, [f"tickers: {exc}"]

    with source:
        for line_number, row in enumerate(reader, start=2):
            symbol = row.get("symbol")
            state = states.get(symbol or "")
            if state is None:
                errors.append(f"tickers row {line_number}: unexpected symbol {symbol!r}")
                continue
            state["rows"] += 1
            _audit_ticker_row(
                row,
                line_number,
                state,
                now,
                interval_warning_seconds,
                errors,
            )

    for symbol, state in states.items():
        state.pop("_previous")
        if state["rows"] == 0:
            errors.append(f"tickers: no rows for {symbol}")
        elif state["latest_age_seconds"] is None:
            errors.append(f"tickers: no valid observation timestamp for {symbol}")
        else:
            age_error = _age_error(
                "tickers", symbol, state["latest_age_seconds"], max_age_seconds
            )
            if age_error:
                errors.append(age_error)
    return states, errors


def _audit_candles(
    path: Path,
    symbols: tuple[str, ...],
    now: datetime,
    max_age_seconds: float,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    states = {symbol: _empty_candle_state() for symbol in symbols}
    errors: list[str] = []
    try:
        source, reader = _read_csv(path, CANDLE_FIELDS)
    except (OSError, UnicodeError, csv.Error, ValueError) as exc:
        return states, [f"candles: {exc}"]

    with source:
        for line_number, row in enumerate(reader, start=2):
            symbol = row.get("symbol")
            state = states.get(symbol or "")
            if state is None:
                errors.append(f"candles row {line_number}: unexpected symbol {symbol!r}")
                continue
            state["rows"] += 1
            try:
                candle = _validate_candle_row(row)
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                state["invalid_rows"] += 1
                errors.append(f"candles row {line_number}: {exc}")
                continue

            _record_candle_timestamp(state, symbol, candle, line_number, errors)

    for symbol, state in states.items():
        previous = state.pop("_previous")
        if state["rows"] == 0:
            errors.append(f"candles: no rows for {symbol}")
        elif previous is not None:
            age = now.timestamp() - previous / 1000
            state["latest_age_seconds"] = round(age, 3)
            age_error = _age_error("candles", symbol, age, max_age_seconds)
            if age_error:
                errors.append(age_error)
    return states, errors


def audit_market_data(
    data_dir: Path,
    *,
    symbols: tuple[str, ...] = DEFAULT_SYMBOLS,
    now: datetime | None = None,
    max_ticker_age_seconds: float = 60.0,
    ticker_gap_warning_seconds: float = 60.0,
    max_candle_age_seconds: float = 180.0,
) -> dict[str, Any]:
    """Stream-audit recorder CSVs and return a JSON-serializable report."""
    if not symbols or len(set(symbols)) != len(symbols):
        raise ValueError("symbols must be non-empty and unique")
    for value, name in (
        (max_ticker_age_seconds, "max_ticker_age_seconds"),
        (ticker_gap_warning_seconds, "ticker_gap_warning_seconds"),
        (max_candle_age_seconds, "max_candle_age_seconds"),
    ):
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"{name} must be a positive finite number")

    checked_at = (now or datetime.now(UTC)).astimezone(UTC)
    tickers, ticker_errors = _audit_tickers(
        data_dir / "tickers.csv",
        symbols,
        checked_at,
        max_ticker_age_seconds,
        ticker_gap_warning_seconds,
    )
    candles, candle_errors = _audit_candles(
        data_dir / "candles_1m.csv",
        symbols,
        checked_at,
        max_candle_age_seconds,
    )
    warnings = []
    for symbol, state in tickers.items():
        if state["missing_exchange_timestamp_rows"]:
            warnings.append(
                f"tickers: exchange_timestamp_utc missing for "
                f"{state['missing_exchange_timestamp_rows']} {symbol} row(s); "
                "observed_at_utc is local poll time, not an exchange timestamp"
            )
        if state["duplicate_or_out_of_order_intervals"]:
            ticker_errors.append(
                f"tickers: {state['duplicate_or_out_of_order_intervals']} "
                f"duplicate or out-of-order interval(s) for {symbol}"
            )
        if state["intervals_over_warning_threshold"]:
            warnings.append(
                f"tickers: {state['intervals_over_warning_threshold']} interval(s) over "
                f"{ticker_gap_warning_seconds:.1f}s for {symbol}; max was "
                f"{state['max_interval_seconds']:.1f}s"
            )

    errors = ticker_errors + candle_errors
    return {
        "checked_at_utc": checked_at.isoformat(),
        "read_only": True,
        "data_dir": str(data_dir),
        "status": "error" if errors else "warning" if warnings else "ok",
        "summary": {
            "error_count": len(errors),
            "warning_count": len(warnings),
            "ticker_rows": sum(state["rows"] for state in tickers.values()),
            "candle_rows": sum(state["rows"] for state in candles.values()),
        },
        "tickers": tickers,
        "candles_1m": candles,
        "errors": errors,
        "warnings": warnings,
        "limitations": [
            (
                "exchange_timestamp_utc may be absent from Kraken ticker responses; "
                "observed_at_utc records local poll time and is not substituted for it"
            )
        ],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True, type=Path, help="Recorder CSV directory")
    parser.add_argument(
        "--symbols",
        default=",".join(DEFAULT_SYMBOLS),
        help="Comma-separated expected symbols (default: recorder markets)",
    )
    parser.add_argument("--max-ticker-age-seconds", type=float, default=60.0)
    parser.add_argument("--ticker-gap-warning-seconds", type=float, default=60.0)
    parser.add_argument("--max-candle-age-seconds", type=float, default=180.0)
    parser.add_argument("--fail-on-warnings", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    symbols = tuple(symbol.strip().upper() for symbol in args.symbols.split(",") if symbol.strip())
    try:
        report = audit_market_data(
            args.data_dir,
            symbols=symbols,
            max_ticker_age_seconds=args.max_ticker_age_seconds,
            ticker_gap_warning_seconds=args.ticker_gap_warning_seconds,
            max_candle_age_seconds=args.max_candle_age_seconds,
        )
    except (OSError, UnicodeError, csv.Error, ValueError) as exc:
        print(f"market data audit failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, allow_nan=False))
    if report["summary"]["error_count"]:
        return 1
    if args.fail_on_warnings and report["summary"]["warning_count"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())