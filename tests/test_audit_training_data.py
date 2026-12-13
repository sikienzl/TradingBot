import hashlib

import pandas as pd
import pytest

from scripts.audit_training_data import audit_training_data, main


def _write_training_csv(path: str | object) -> object:
    frame = pd.DataFrame(
        {
            "timestamp": [
                "2026-12-13T10:00:00Z",
                "2026-12-13T11:00:00Z",
                "2026-12-13T12:00:00Z",
                "2026-12-13T13:00:00Z",
                "2026-12-13T14:00:00Z",
                "2026-12-13T15:00:00Z",
                "2026-12-13T16:00:00Z",
                "2026-12-13T17:00:00Z",
            ],
            "coin": ["ETH/EUR"] * 8,
            "close": [100.0, 101.0, 102.0, 103.0, 104.0, 105.0, 106.0, 107.0],
        }
    )
    frame.to_csv(path, index=False)
    return path


def test_audit_reports_checksum_rows_and_per_coin_stats(tmp_path):
    data_path = tmp_path / "training.csv"
    _write_training_csv(data_path)

    report = audit_training_data(data_path, horizon=2)

    assert report["read_only"] is True
    assert report["status"] == "ok"
    assert report["rows"] == 8
    assert report["source_sha256"] == hashlib.sha256(data_path.read_bytes()).hexdigest()
    assert report["per_coin"]["ETH/EUR"]["rows"] == 8
    assert set(report["label_counts"]) <= {"halten", "kaufen", "verkaufen"}


def test_audit_applies_inclusive_cutoff(tmp_path):
    data_path = tmp_path / "training.csv"
    _write_training_csv(data_path)

    report = audit_training_data(
        data_path,
        cutoff="2026-12-13T12:00:00Z",
        horizon=2,
    )

    assert report["cutoff"] == "2026-12-13T12:00:00+00:00"
    assert report["rows"] == 3


def test_audit_rejects_missing_or_empty_input(tmp_path):
    missing = tmp_path / "missing.csv"
    with pytest.raises(FileNotFoundError):
        audit_training_data(missing)

    data_path = tmp_path / "empty.csv"
    data_path.write_text("timestamp,coin,close\n", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        audit_training_data(data_path)


def test_audit_rejects_invalid_cutoff(tmp_path):
    data_path = tmp_path / "training.csv"
    _write_training_csv(data_path)

    with pytest.raises(ValueError, match="valid ISO-8601"):
        audit_training_data(data_path, cutoff="not-a-date")


def test_audit_rejects_invalid_horizon(tmp_path):
    data_path = tmp_path / "training.csv"
    _write_training_csv(data_path)

    with pytest.raises(ValueError, match="horizon must be positive"):
        audit_training_data(data_path, horizon=0)


def test_cli_prints_json_and_returns_success(tmp_path, capsys):
    data_path = tmp_path / "training.csv"
    _write_training_csv(data_path)

    exit_code = main(["--data-path", str(data_path), "--horizon", "2"])

    assert exit_code == 0
    output = capsys.readouterr().out
    assert '"read_only": true' in output
    assert '"source_sha256"' in output
