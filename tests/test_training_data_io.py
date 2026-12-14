import json

import pandas as pd
import pytest

from src.training_data_io import (
    apply_inclusive_cutoff,
    parse_utc_cutoff,
    sha256_file,
    write_atomic_csv,
    write_atomic_json,
)


def test_parse_utc_cutoff_normalizes_timezone(tmp_path):
    assert parse_utc_cutoff("2026-12-16T12:30:00+02:00") == pd.Timestamp(
        "2026-12-16 10:30:00+00:00"
    )


@pytest.mark.parametrize("value", ["", "not-a-date", "2026-13-01"])
def test_parse_utc_cutoff_rejects_invalid_values(value):
    with pytest.raises(ValueError, match="valid ISO-8601"):
        parse_utc_cutoff(value)


def test_apply_inclusive_cutoff_keeps_boundary():
    frame = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(
                ["2026-12-16T10:00:00Z", "2026-12-16T11:00:00Z"],
                utc=True,
            ).tz_localize(None),
            "coin": ["BTC", "ETH"],
        }
    )
    result = apply_inclusive_cutoff(frame, pd.Timestamp("2026-12-16 11:00:00"))
    assert len(result) == 2


def test_apply_inclusive_cutoff_requires_timestamp():
    with pytest.raises(ValueError, match="timestamp column"):
        apply_inclusive_cutoff(pd.DataFrame({"close": [1.0]}), pd.Timestamp("2026-01-01"))


def test_apply_inclusive_cutoff_accepts_aware_cutoff():
    frame = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(
                ["2026-12-16T10:00:00Z", "2026-12-16T11:00:00Z"],
                utc=True,
            ).tz_localize(None),
        }
    )
    cutoff = pd.Timestamp("2026-12-16T12:00:00+01:00")
    assert len(apply_inclusive_cutoff(frame, cutoff)) == 2


def test_atomic_writers_checksum_and_cleanup(tmp_path):
    csv_path = tmp_path / "training.csv"
    json_path = tmp_path / "manifest.json"

    write_atomic_csv(csv_path, pd.DataFrame({"coin": ["BTC"], "close": [100.0]}))
    write_atomic_json(json_path, {"rows": 1})

    assert pd.read_csv(csv_path).to_dict("records") == [{"coin": "BTC", "close": 100.0}]
    assert json.loads(json_path.read_text()) == {"rows": 1}
    assert len(sha256_file(csv_path)) == 64
    assert list(tmp_path.glob("*.tmp")) == []


@pytest.mark.parametrize("writer_name", ["write_atomic_csv", "write_atomic_json"])
def test_atomic_writer_replace_failure_cleans_temp(tmp_path, monkeypatch, writer_name):
    import src.training_data_io as io_module

    target = tmp_path / ("training.csv" if writer_name == "write_atomic_csv" else "manifest.json")
    target.write_text("original", encoding="utf-8")

    def fail_replace(_source, _target):
        raise OSError("replace failed")

    monkeypatch.setattr(io_module.os, "replace", fail_replace)

    writer = getattr(io_module, writer_name)
    with pytest.raises(OSError, match="replace failed"):
        if writer_name == "write_atomic_csv":
            writer(target, pd.DataFrame({"coin": ["BTC"]}))
        else:
            writer(target, {"rows": 1})

    assert target.read_text(encoding="utf-8") == "original"
    assert sorted(path.name for path in tmp_path.iterdir()) == [target.name]
