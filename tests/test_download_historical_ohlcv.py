"""Tests for the historical OHLCV downloader (no network access)."""

import csv
import hashlib
import io
import zipfile
from datetime import date

import pandas as pd
import pytest

from scripts import download_historical_ohlcv as dl

MS_2024 = 1704067200000  # 2024-01-01T00:00:00Z
US_2025 = 1735689600000000  # 2025-01-01T00:00:00Z


def _zip(lines: list[str], name: str = "ETHEUR-1h-2025-01.csv") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr(name, "\n".join(lines) + "\n")
    return buffer.getvalue()


def _kline(open_time: int, o="100", h="101", low="99", c="100.5", v="12.5") -> str:
    return f"{open_time},{o},{h},{low},{c},{v},0,0,5,0,0,0"


def _checksum(archive: bytes, name: str = "x.zip") -> bytes:
    return f"{hashlib.sha256(archive).hexdigest()}  {name}\n".encode()


class FakeArchive:
    def __init__(self, files: dict[str, bytes | None]):
        self.files = files
        self.calls: list[str] = []

    def __call__(self, url: str) -> bytes | None:
        self.calls.append(url)
        return self.files.get(url)


def test_month_range_and_validation():
    assert dl.month_range("2024-11", "2025-02") == ["2024-11", "2024-12", "2025-01", "2025-02"]
    assert dl.month_range("2025-03", "2025-01") == []
    for bad in ("2025-13", "25-01", "2025/01", ""):
        with pytest.raises(ValueError, match="YYYY-MM"):
            dl.parse_month(bad)


def test_archive_url_rejects_injection_and_unknown_interval():
    url = dl.archive_url("ETHEUR", "1h", "2025-01")
    assert url == (
        "https://data.binance.vision/data/spot/monthly/klines/ETHEUR/1h/ETHEUR-1h-2025-01.zip"
    )
    for symbol in ("../ETH", "eth", "ETH EUR", "ETHEUR/../x"):
        with pytest.raises(ValueError, match="invalid symbol"):
            dl.archive_url(symbol, "1h", "2025-01")
    with pytest.raises(ValueError, match="interval"):
        dl.archive_url("ETHEUR", "2h", "2025-01")


def test_http_fetch_refuses_foreign_hosts():
    with pytest.raises(ValueError, match="outside"):
        dl.http_fetch("https://example.com/x.zip")


def test_coin_of():
    assert dl.coin_of("ETHEUR") == "ETH"
    assert dl.coin_of("SUIUSDT") == "SUI"
    assert dl.coin_of("EUR") == "EUR"


def test_timestamps_handle_milliseconds_and_microseconds():
    assert dl.normalise_open_time(MS_2024) == MS_2024
    assert dl.normalise_open_time(US_2025) == US_2025 // 1000
    rows, rejected = dl.parse_kline_zip(_zip([_kline(MS_2024), _kline(US_2025)]), "ETH")
    assert rejected == 0
    assert [r["timestamp"] for r in rows] == [
        "2024-01-01T00:00:00+00:00",
        "2025-01-01T00:00:00+00:00",
    ]
    assert rows[0]["coin"] == "ETH"


def test_header_rows_are_ignored_and_bad_candles_counted():
    archive = _zip(
        [
            "open_time,open,high,low,close,volume",
            _kline(MS_2024),
            _kline(MS_2024 + 3_600_000, h="98"),
            _kline(MS_2024 + 7_200_000, o="0"),
            _kline(MS_2024 + 10_800_000, c="nan"),
            _kline(MS_2024 + 14_400_000, v="-1"),
            "garbage,1,2",
            "1704067200000,1",
        ]
    )
    rows, rejected = dl.parse_kline_zip(archive, "ETH")
    assert len(rows) == 1
    assert rejected == 5


def test_archive_shape_is_enforced():
    with pytest.raises(dl.IntegrityError, match="not a zip"):
        dl.parse_kline_zip(b"not a zip", "ETH")
    two = io.BytesIO()
    with zipfile.ZipFile(two, "w") as bundle:
        bundle.writestr("a.csv", "1")
        bundle.writestr("b.csv", "2")
    with pytest.raises(dl.IntegrityError, match="exactly one"):
        dl.parse_kline_zip(two.getvalue(), "ETH")


def test_checksum_verification():
    archive = _zip([_kline(MS_2024)])
    dl.verify_checksum(archive, _checksum(archive))
    with pytest.raises(dl.IntegrityError, match="mismatch"):
        dl.verify_checksum(archive + b"x", _checksum(archive))
    for bad in (b"", b"zzz  file", b"abc"):
        with pytest.raises(dl.IntegrityError, match="malformed"):
            dl.verify_checksum(archive, bad)


def _files(symbol, interval, month, archive, checksum):
    url = dl.archive_url(symbol, interval, month)
    return {url: archive, url + ".CHECKSUM": checksum}


def test_collect_downloads_skips_absent_and_current_month():
    good = _zip([_kline(MS_2024)])
    fetch = FakeArchive(_files("ETHEUR", "1h", "2025-01", good, _checksum(good)))
    logs: list[str] = []
    rows, failures = dl.collect(
        ["ETHEUR"],
        "1h",
        ["2024-12", "2025-01", "2026-12"],
        fetch,
        today=date(2026, 12, 5),
        log=logs.append,
    )
    assert len(rows) == 1
    assert failures == []
    assert any(line.startswith("absent") for line in logs)
    assert any("not complete" in line for line in logs)
    assert not any("2026-12" in call for call in fetch.calls)


def test_collect_reports_checksum_failure_without_using_the_rows():
    good = _zip([_kline(MS_2024)])
    fetch = FakeArchive(_files("ETHEUR", "1h", "2025-01", good, _checksum(b"other")))
    rows, failures = dl.collect(
        ["ETHEUR"], "1h", ["2025-01"], fetch, today=date(2026, 12, 5), log=lambda _: None
    )
    assert rows == []
    assert failures and "mismatch" in failures[0]


def test_collect_fails_closed_without_a_published_checksum():
    good = _zip([_kline(MS_2024)])
    url = dl.archive_url("ETHEUR", "1h", "2025-01")
    fetch = FakeArchive({url: good})
    rows, failures = dl.collect(
        ["ETHEUR"], "1h", ["2025-01"], fetch, today=date(2026, 12, 5), log=lambda _: None
    )
    assert rows == []
    assert failures and "no published checksum" in failures[0]


def test_write_csv_sorts_dedupes_and_loads_in_the_backtester_format(tmp_path):
    rows, _ = dl.parse_kline_zip(
        _zip([_kline(MS_2024 + 3_600_000), _kline(MS_2024), _kline(MS_2024)]), "ETH"
    )
    out = tmp_path / "nested" / "ohlcv.csv"
    assert dl.write_csv(rows, out) == 2
    with out.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        assert tuple(reader.fieldnames or ()) == dl.CSV_FIELDS
        stamps = [row["timestamp"] for row in reader]
    assert stamps == sorted(stamps)
    frame = pd.read_csv(out)
    assert set(frame.columns) >= {"timestamp", "coin", "open", "high", "low", "close", "volume"}
    assert not list(out.parent.glob("*.tmp"))


def test_main_end_to_end_and_exit_codes(tmp_path, capsys):
    good = _zip([_kline(MS_2024)])
    files = _files("ETHEUR", "1h", "2025-01", good, _checksum(good))
    out = tmp_path / "o.csv"
    args = ["--symbols", "etheur", "--start", "2025-01", "--end", "2025-01", "--output", str(out)]
    assert dl.main(args, fetch=FakeArchive(files)) == 0
    assert out.exists()
    broken = _files("ETHEUR", "1h", "2025-01", good, _checksum(b"other"))
    assert dl.main(args, fetch=FakeArchive(broken)) == 1
    assert dl.main(args, fetch=FakeArchive({})) == 1
    bad_symbol = ["--symbols", "../x", "--start", "2025-01", "--end", "2025-01", "--output", str(out)]
    assert dl.main(bad_symbol, fetch=FakeArchive({})) == 2
    reversed_range = ["--symbols", "ETHEUR", "--start", "2025-03", "--end", "2025-01", "--output", str(out)]
    assert dl.main(reversed_range, fetch=FakeArchive({})) == 2
    assert "error:" in capsys.readouterr().err
