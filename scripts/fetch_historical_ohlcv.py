"""Fetch paginated Kraken OHLCV history into an immutable CSV snapshot."""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import ccxt
import pandas as pd

from src.training_data_io import sha256_file, write_atomic_csv, write_atomic_json

TIMEFRAME_MS: dict[str, int] = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
    "1d": 86_400_000,
}


def parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp must include a timezone: {value}")
    return parsed.astimezone(UTC)


def fetch_symbol_history(
    exchange: Any,
    symbol: str,
    *,
    timeframe: str,
    start: datetime,
    end: datetime,
    limit: int = 720,
    retries: int = 3,
    retry_delay_seconds: float = 2.0,
) -> pd.DataFrame:
    """Fetch complete chronological history for one symbol."""
    if timeframe not in TIMEFRAME_MS:
        raise ValueError(f"unsupported timeframe: {timeframe}")
    if end < start:
        raise ValueError("end must not be before start")
    if limit <= 0:
        raise ValueError("limit must be positive")

    start_ms = int(start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)
    interval_ms = TIMEFRAME_MS[timeframe]
    rows: dict[int, tuple[float, float, float, float, float]] = {}
    since_ms = start_ms

    while since_ms <= end_ms:
        batch = _fetch_page(
            exchange,
            symbol,
            timeframe,
            since_ms,
            limit,
            retries,
            retry_delay_seconds,
        )
        if not batch:
            break

        newest_ms, accepted = _ingest_batch(
            batch,
            symbol,
            since_ms,
            start_ms,
            end_ms,
            rows,
        )
        since_ms = _next_cursor(
            batch,
            newest_ms,
            accepted,
            since_ms,
            interval_ms,
            symbol,
        )

    if not rows:
        return pd.DataFrame(columns=["timestamp", "symbol", "open", "high", "low", "close", "volume"])

    frame = pd.DataFrame(
        [
            {
                "timestamp": pd.Timestamp(timestamp_ms, unit="ms", tz="UTC").isoformat(),
                "symbol": symbol,
                "open": values[0],
                "high": values[1],
                "low": values[2],
                "close": values[3],
                "volume": values[4],
            }
            for timestamp_ms, values in sorted(rows.items())
        ]
    )
    return frame


def _fetch_page(
    exchange: Any,
    symbol: str,
    timeframe: str,
    since_ms: int,
    limit: int,
    retries: int,
    retry_delay_seconds: float,
) -> list[list[Any]]:
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            batch = exchange.fetch_ohlcv(
                symbol,
                timeframe,
                since=since_ms,
                limit=limit,
            )
            return batch or []
        except (ccxt.NetworkError, ccxt.ExchangeError) as exc:
            last_error = exc
            if attempt + 1 < retries:
                time.sleep(retry_delay_seconds * (attempt + 1))
    if last_error is not None:
        raise RuntimeError(f"historical fetch failed for {symbol}: {last_error}") from last_error
    return []


def _ingest_batch(
    batch: list[list[Any]],
    symbol: str,
    since_ms: int,
    start_ms: int,
    end_ms: int,
    rows: dict[int, tuple[float, float, float, float, float]],
) -> tuple[int, int]:
    """Add in-range rows and return the newest timestamp and accepted count."""
    newest_ms = since_ms
    accepted = 0
    for row in batch:
        timestamp_ms = int(row[0])
        if timestamp_ms < start_ms or timestamp_ms > end_ms:
            continue
        if timestamp_ms >= since_ms:
            newest_ms = max(newest_ms, timestamp_ms)
        if timestamp_ms not in rows:
            accepted += 1
        rows[timestamp_ms] = (
            float(row[1]),
            float(row[2]),
            float(row[3]),
            float(row[4]),
            float(row[5]),
        )
    return newest_ms, accepted


def _next_cursor(
    batch: list[list[Any]],
    newest_ms: int,
    accepted: int,
    since_ms: int,
    interval_ms: int,
    symbol: str,
) -> int:
    next_ms = newest_ms + interval_ms
    if accepted == 0:
        next_ms = int(batch[-1][0]) + interval_ms
    if next_ms <= since_ms:
        raise RuntimeError(f"historical fetch stalled for {symbol}")
    return next_ms


def fetch_history(
    exchange: Any,
    symbols: list[str],
    *,
    timeframe: str,
    start: datetime,
    end: datetime,
    limit: int = 720,
) -> pd.DataFrame:
    frames = [
        fetch_symbol_history(
            exchange,
            symbol,
            timeframe=timeframe,
            start=start,
            end=end,
            limit=limit,
        )
        for symbol in symbols
    ]
    if not frames:
        return pd.DataFrame(columns=["timestamp", "symbol", "open", "high", "low", "close", "volume"])
    return pd.concat(frames, ignore_index=True).sort_values(["timestamp", "symbol"]).reset_index(drop=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", action="append", required=True)
    parser.add_argument("--timeframe", default="1h", choices=sorted(TIMEFRAME_MS))
    parser.add_argument("--start", required=True, help="Inclusive UTC ISO-8601 start")
    parser.add_argument("--end", required=True, help="Inclusive UTC ISO-8601 end")
    parser.add_argument("--limit", type=int, default=720)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--allow-overwrite", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        start = parse_utc(args.start)
        end = parse_utc(args.end)
        if end < start:
            raise ValueError("end must not be before start")

        exchange = ccxt.kraken({"enableRateLimit": True})
        exchange.load_markets()
        frame = fetch_history(
            exchange,
            args.symbol,
            timeframe=args.timeframe,
            start=start,
            end=end,
            limit=args.limit,
        )

        args.output_dir.mkdir(parents=True, exist_ok=True)
        csv_path = args.output_dir / "candles.csv"
        manifest_path = args.output_dir / "historical_manifest.json"
        if not args.allow_overwrite and (csv_path.exists() or manifest_path.exists()):
            raise FileExistsError(f"historical snapshot already exists: {args.output_dir}")

        write_atomic_csv(csv_path, frame)
        manifest: dict[str, Any] = {
            "kind": "historical_ohlcv",
            "exchange": "kraken",
            "symbols": sorted(set(args.symbol)),
            "timeframe": args.timeframe,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "rows": len(frame),
            "snapshot_sha256": sha256_file(csv_path),
            "snapshot_path": str(csv_path),
        }
        write_atomic_json(manifest_path, manifest)
    except (OSError, ValueError, RuntimeError, ccxt.BaseError, pd.errors.ParserError) as exc:
        print(f"historical OHLCV fetch failed: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(manifest, indent=2, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
