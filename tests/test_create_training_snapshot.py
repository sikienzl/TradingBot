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


def test_snapshot_rolls_back_partial_pair(tmp_path, monkeypatch):
    source = tmp_path / "source.csv"
    output_dir = tmp_path / "snapshot"
    _write_training_csv(source)

    import scripts.create_training_snapshot as snapshot_module

    def fail_manifest(_path, _payload):
        raise OSError("manifest write failed")

    monkeypatch.setattr(snapshot_module, "write_atomic_json", fail_manifest)

    with pytest.raises(OSError, match="manifest write failed"):
        snapshot_module.create_training_snapshot(
            source,
            output_dir,
            cutoff="2026-12-13T12:00:00Z",
        )

    assert not (output_dir / "training_data.csv").exists()
    assert not (output_dir / "snapshot_manifest.json").exists()


@pytest.mark.parametrize(
    ("writer_name", "error_message"),
    [
        ("write_atomic_csv", "csv write failed"),
        ("write_atomic_json", "manifest write failed"),
    ],
)
def test_snapshot_rolls_back_existing_pair_on_write_failure(
    tmp_path,
    monkeypatch,
    writer_name,
    error_message,
):
    source = tmp_path / "source.csv"
    output_dir = tmp_path / "snapshot"
    _write_training_csv(source)

    create_training_snapshot(source, output_dir, cutoff="2026-12-13T12:00:00Z")
    old_csv = (output_dir / "training_data.csv").read_bytes()
    old_manifest = (output_dir / "snapshot_manifest.json").read_bytes()

    import scripts.create_training_snapshot as snapshot_module

    def fail_writer(*_args, **_kwargs):
        raise OSError(error_message)

    monkeypatch.setattr(snapshot_module, writer_name, fail_writer)

    with pytest.raises(OSError, match=error_message):
        create_training_snapshot(
            source,
            output_dir,
            cutoff="2026-12-13T13:00:00Z",
            allow_overwrite=True,
        )

    assert (output_dir / "training_data.csv").read_bytes() == old_csv
    assert (output_dir / "snapshot_manifest.json").read_bytes() == old_manifest


def test_snapshot_rejects_missing_source(tmp_path):
    with pytest.raises(FileNotFoundError, match="training data file"):
        create_training_snapshot(
            tmp_path / "missing.csv",
            tmp_path / "snapshot",
            cutoff="2026-12-13T12:00:00Z",
        )


def test_snapshot_rejects_missing_timestamp(tmp_path):
    data_path = tmp_path / "source.csv"
    pd.DataFrame({"coin": ["BTC/EUR"], "close": [100.0]}).to_csv(
        data_path, index=False
    )

    with pytest.raises(ValueError, match="timestamp column"):
        create_training_snapshot(
            data_path,
            tmp_path / "snapshot",
            cutoff="2026-12-13T12:00:00Z",
        )


def test_snapshot_sorting_without_coin_column(tmp_path):
    data_path = tmp_path / "source.csv"
    pd.DataFrame(
        {
            "timestamp": ["2026-12-13T12:00:00Z", "2026-12-13T10:00:00Z"],
            "close": [102.0, 100.0],
        }
    ).to_csv(data_path, index=False)

    manifest = create_training_snapshot(
        data_path,
        tmp_path / "snapshot",
        cutoff="2026-12-13T12:00:00Z",
    )

    saved = pd.read_csv(tmp_path / "snapshot" / "training_data.csv")
    assert saved["timestamp"].tolist() == [
        "2026-12-13 10:00:00",
        "2026-12-13 12:00:00",
    ]
    assert manifest["coins"] == []
