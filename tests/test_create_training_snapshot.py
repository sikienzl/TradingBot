import hashlib
import json

import pandas as pd
import pytest

from scripts.create_training_snapshot import create_training_snapshot, main


def _write_training_csv(path: object) -> None:
    pd.DataFrame(
        {
            "timestamp": [
                "2026-12-13T10:00:00Z",
                "2026-12-13T12:00:00Z",
                "2026-12-13T11:00:00Z",
                "2026-12-13T13:00:00Z",
            ],
            "coin": ["ETH/EUR", "ETH/EUR", "BTC/EUR", "BTC/EUR"],
            "close": [100.0, 102.0, 50.0, 52.0],
        }
    ).to_csv(path, index=False)


def test_snapshot_is_sorted_cut_off_and_checksummed(tmp_path):
    data_path = tmp_path / "source.csv"
    output_dir = tmp_path / "snapshot"
    _write_training_csv(data_path)

    manifest = create_training_snapshot(
        data_path,
        output_dir,
        cutoff="2026-12-13T12:00:00Z",
    )

    snapshot = output_dir / "training_data.csv"
    saved = pd.read_csv(snapshot)
    assert len(saved) == 3
    assert saved["timestamp"].tolist() == [
        "2026-12-13 10:00:00",
        "2026-12-13 11:00:00",
        "2026-12-13 12:00:00",
    ]
    assert manifest["rows"] == 3
    assert manifest["coins"] == ["BTC/EUR", "ETH/EUR"]
    assert manifest["source_sha256"] == hashlib.sha256(data_path.read_bytes()).hexdigest()
    assert manifest["snapshot_sha256"] == hashlib.sha256(snapshot.read_bytes()).hexdigest()
    assert json.loads((output_dir / "snapshot_manifest.json").read_text())["rows"] == 3


def test_snapshot_rejects_existing_output_without_override(tmp_path):
    data_path = tmp_path / "source.csv"
    output_dir = tmp_path / "snapshot"
    _write_training_csv(data_path)

    create_training_snapshot(
        data_path,
        output_dir,
        cutoff="2026-12-13T12:00:00Z",
    )

    with pytest.raises(FileExistsError, match="snapshot already exists"):
        create_training_snapshot(
            data_path,
            output_dir,
            cutoff="2026-12-13T12:00:00Z",
        )


def test_snapshot_allow_overwrite_replaces_files(tmp_path):
    data_path = tmp_path / "source.csv"
    output_dir = tmp_path / "snapshot"
    _write_training_csv(data_path)

    create_training_snapshot(
        data_path,
        output_dir,
        cutoff="2026-12-13T12:00:00Z",
    )
    manifest = create_training_snapshot(
        data_path,
        output_dir,
        cutoff="2026-12-13T13:00:00Z",
        allow_overwrite=True,
    )

    assert manifest["rows"] == 4


def test_snapshot_rejects_empty_cutoff_result(tmp_path):
    data_path = tmp_path / "source.csv"
    output_dir = tmp_path / "snapshot"
    _write_training_csv(data_path)

    with pytest.raises(ValueError, match="empty after applying the cutoff"):
        create_training_snapshot(
            data_path,
            output_dir,
            cutoff="2026-12-12T12:00:00Z",
        )


def test_snapshot_rejects_invalid_cutoff(tmp_path):
    data_path = tmp_path / "source.csv"
    output_dir = tmp_path / "snapshot"
    _write_training_csv(data_path)

    with pytest.raises(ValueError, match="valid ISO-8601"):
        create_training_snapshot(
            data_path,
            output_dir,
            cutoff="not-a-date",
        )


def test_snapshot_cli_prints_manifest(tmp_path, capsys):
    data_path = tmp_path / "source.csv"
    output_dir = tmp_path / "snapshot"
    _write_training_csv(data_path)

    exit_code = main(
        [
            "--data-path",
            str(data_path),
            "--output-dir",
            str(output_dir),
            "--cutoff",
            "2026-12-13T12:00:00Z",
        ]
    )

    assert exit_code == 0
    assert '"snapshot_sha256"' in capsys.readouterr().out
