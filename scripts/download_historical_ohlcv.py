"""Download public historical OHLCV candles for offline research and backtests.

Source: the Binance Data Collection archive (``data.binance.vision``), which
serves free monthly spot kline archives without an API key, back to each
pair's listing. Kraken's own OHLC endpoint only returns the latest 720
candles, so it cannot provide deep history.

The output CSV (``timestamp,coin,open,high,low,close,volume``) is the format
:func:`src.historical_backtest.load_ohlcv` reads. Prices come from a different
venue than Kraken execution: use them to compare strategies and to train and
validate models, never as a record of Kraken fills or spreads.

Every archive is verified against its published SHA-256 checksum, size-capped
and parsed in memory (nothing is extracted to disk). A missing month is
reported and skipped, a checksum mismatch is an error and exits non-zero.

    python -m scripts.download_historical_ohlcv --symbols ETHEUR,SOLEUR \
        --interval 1h --start 2025-01 --end 2025-11 --output data/ohlcv_1h.csv
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import math
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path

BASE_URL = "https://data.binance.vision/data/spot/monthly/klines"
INTERVALS = ("1m", "5m", "15m", "30m", "1h", "4h", "1d")
MAX_DOWNLOAD_BYTES = 64 * 1024 * 1024
MAX_CSV_BYTES = 256 * 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 30
MAX_ATTEMPTS = 3
QUOTE_ASSETS = ("EUR", "USDT", "USDC", "BTC")
CSV_FIELDS = ("timestamp", "coin", "open", "high", "low", "close", "volume")
_SYMBOL = re.compile(r"[A-Z0-9]{5,12}")
_MONTH = re.compile(r"(\d{4})-(0[1-9]|1[0-2])")

Fetcher = Callable[[str], bytes | None]


class IntegrityError(RuntimeError):
    """An archive failed its checksum or size checks."""


def parse_month(value: str) -> tuple[int, int]:
    match = _MONTH.fullmatch(value.strip())
    if not match:
        raise ValueError(f"month must look like YYYY-MM, got {value!r}")
    return int(match.group(1)), int(match.group(2))


def month_range(start: str, end: str) -> list[str]:
    """Inclusive list of ``YYYY-MM`` strings; empty when ``end`` precedes ``start``."""
    (year, month), (end_year, end_month) = parse_month(start), parse_month(end)
    months = []
    while (year, month) <= (end_year, end_month):
        months.append(f"{year:04d}-{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return months


def archive_url(symbol: str, interval: str, month: str) -> str:
    if not _SYMBOL.fullmatch(symbol):
        raise ValueError(f"invalid symbol {symbol!r}")
    if interval not in INTERVALS:
        raise ValueError(f"interval must be one of {', '.join(INTERVALS)}")
    parse_month(month)
    return f"{BASE_URL}/{symbol}/{interval}/{symbol}-{interval}-{month}.zip"


def coin_of(symbol: str) -> str:
    """Base asset of a pair, e.g. ``ETHEUR`` -> ``ETH``."""
    for quote in QUOTE_ASSETS:
        if symbol.endswith(quote) and len(symbol) > len(quote):
            return symbol[: -len(quote)]
    return symbol


def http_fetch(url: str) -> bytes | None:
    """GET ``url`` with bounded retries; ``None`` for 404, raises on persistent failure."""
    if not url.startswith(BASE_URL + "/"):
        raise ValueError("refusing to fetch outside the Binance data archive")
    last_error: Exception | None = None
    for attempt in range(MAX_ATTEMPTS):
        try:
            with urllib.request.urlopen(url, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                body = response.read(MAX_DOWNLOAD_BYTES + 1)
            if len(body) > MAX_DOWNLOAD_BYTES:
                raise IntegrityError(f"download exceeds {MAX_DOWNLOAD_BYTES} bytes: {url}")
            return body
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            last_error = exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
        time.sleep(2**attempt)
    raise RuntimeError(f"giving up on {url}: {last_error}")


def verify_checksum(archive: bytes, checksum_file: bytes) -> None:
    """Raise :class:`IntegrityError` unless the published SHA-256 matches ``archive``."""
    text = checksum_file.decode("utf-8", errors="replace").split()
    expected = text[0].lower() if text else ""
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise IntegrityError("checksum file is malformed")
    if hashlib.sha256(archive).hexdigest() != expected:
        raise IntegrityError("SHA-256 mismatch")


def normalise_open_time(raw: int) -> int:
    """Milliseconds since epoch; Binance archives switched to microseconds in 2025."""
    return raw // 1000 if raw > 10**14 else raw


def parse_kline_zip(archive: bytes, coin: str) -> tuple[list[dict[str, str]], int]:
    """Valid candle rows of one monthly archive and the count of rejected rows."""
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            members = bundle.infolist()
            if len(members) != 1 or members[0].file_size > MAX_CSV_BYTES:
                raise IntegrityError("archive must hold exactly one reasonably sized CSV")
            raw = bundle.read(members[0])
    except zipfile.BadZipFile as exc:
        raise IntegrityError(f"not a zip archive: {exc}") from exc
    rows: list[dict[str, str]] = []
    rejected = 0
    for record in csv.reader(io.StringIO(raw.decode("utf-8"))):
        if not record or not record[0].strip().isdigit():
            continue  # header row
        candle = _candle(record, coin)
        if candle is None:
            rejected += 1
        else:
            rows.append(candle)
    return rows, rejected


def _candle(record: list[str], coin: str) -> dict[str, str] | None:
    try:
        opened = normalise_open_time(int(record[0]))
        o, h, low, c, volume = (float(record[i]) for i in range(1, 6))
        stamp = datetime.fromtimestamp(opened / 1000, tz=UTC)
    except (IndexError, ValueError, OverflowError, OSError):
        return None
    prices = (o, h, low, c)
    if not all(math.isfinite(p) and p > 0.0 for p in prices):
        return None
    if not math.isfinite(volume) or volume < 0.0 or h < max(o, c, low) or low > min(o, c, h):
        return None
    return {
        "timestamp": stamp.isoformat(),
        "coin": coin,
        "open": record[1],
        "high": record[2],
        "low": record[3],
        "close": record[4],
        "volume": record[5],
    }


def collect(
    symbols: list[str],
    interval: str,
    months: list[str],
    fetch: Fetcher,
    *,
    today: date | None = None,
    log: Callable[[str], None] = print,
) -> tuple[list[dict[str, str]], list[str]]:
    """Rows for every available month and a list of integrity failures.

    The running month is skipped (its monthly archive does not exist yet and an
    incomplete candle must not enter research data).
    """
    current = (today or datetime.now(UTC).date()).strftime("%Y-%m")
    rows: list[dict[str, str]] = []
    failures: list[str] = []
    for symbol in symbols:
        coin = coin_of(symbol)
        for month in months:
            if month >= current:
                log(f"skip   {symbol} {month}: month not complete")
                continue
            url = archive_url(symbol, interval, month)
            try:
                archive = fetch(url)
                if archive is None:
                    log(f"absent {symbol} {month}")
                    continue
                checksum = fetch(url + ".CHECKSUM")
                if checksum is None:
                    raise IntegrityError("no published checksum")
                verify_checksum(archive, checksum)
                parsed, rejected = parse_kline_zip(archive, coin)
            except IntegrityError as exc:
                failures.append(f"{symbol} {month}: {exc}")
                log(f"FAIL   {symbol} {month}: {exc}")
                continue
            rows.extend(parsed)
            log(f"ok     {symbol} {month}: {len(parsed)} candles, {rejected} rejected")
    return rows, failures


def write_csv(rows: list[dict[str, str]], output: Path) -> int:
    """Write sorted, de-duplicated rows atomically; returns the row count."""
    unique = {(row["timestamp"], row["coin"]): row for row in rows}
    ordered = sorted(unique.values(), key=lambda row: (row["timestamp"], row["coin"]))
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=output.parent, prefix=output.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
            writer.writeheader()
            writer.writerows(ordered)
        os.replace(tmp_name, output)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return len(ordered)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--symbols", required=True, help="comma list, e.g. ETHEUR,SOLEUR")
    parser.add_argument("--interval", default="1h", choices=INTERVALS)
    parser.add_argument("--start", required=True, help="first month, YYYY-MM")
    parser.add_argument("--end", required=True, help="last month, YYYY-MM")
    parser.add_argument("--output", required=True, type=Path)
    return parser


def main(argv: list[str] | None = None, fetch: Fetcher = http_fetch) -> int:
    args = _build_arg_parser().parse_args(argv)
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    try:
        months = month_range(args.start, args.end)
        for symbol in symbols:
            archive_url(symbol, args.interval, months[0] if months else args.start)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not symbols or not months:
        print("error: need at least one symbol and a non-empty month range", file=sys.stderr)
        return 2
    rows, failures = collect(symbols, args.interval, months, fetch)
    if not rows:
        print("error: no candles downloaded", file=sys.stderr)
        return 1
    count = write_csv(rows, args.output)
    print(f"wrote {count} candles to {args.output}")
    if failures:
        print(f"{len(failures)} archive(s) failed verification", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
