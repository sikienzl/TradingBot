import json

import pandas as pd

from scripts.create_training_snapshot import create_training_snapshot
from scripts.merge_training_snapshots import main, merge_training_snapshots


def _create_snapshot(tmp_path, name, rows, cutoff):
    source = tmp_path / f"{name}-source.csv"
    output = tmp_path / name
    pd.DataFrame(rows).to_csv(source, index=False)
    create_training_snapshot(source, output, cutoff=cutoff)
    return output


def test_merge_deduplicates_overlap_and_preserves_inputs(tmp_path):
    first = _create_snapshot(
        tmp_path,
        "snapshot-1",
        [
            {"timestamp": "2026-12-17T10:00:00Z", "coin": "ETH/EUR", "close": 100.0},
            {"timestamp": "2026-12-17T11:00:00Z", "coin": "ETH/EUR", "close": 101.0},
        ],
        "2026-12-17T11:00:00Z",
    )
    second = _create_snapshot(
        tmp_path,
        "snapshot-2",
        [
            {"timestamp": "2026-12-17T11:00:00Z", "coin": "ETH/EUR", "close": 101.0},
            {"timestamp": "2026-12-17T12:00:00Z", "coin": "ETH/EUR", "close": 102.0},
        ],
        "2026-12-17T12:00:00Z",
    )

    result = merge_training_snapshots([first, second], tmp_path / "merged")

    merged = pd.read_csv(tmp_path / "merged" / "training_data.csv")
    assert len(merged) == 3
    assert result["source_count"] == 2
    assert result["snapshot_rows"] == [2, 2]
    assert result["overlap_rows"] == 1
    assert result["duplicate_rows_dropped"] == 1
    assert result["added_rows"] == 1

    manifest = json.loads((tmp_path / "merged" / "snapshot_manifest.json").read_text())
    summary = json.loads((tmp_path / "merged" / "merge_summary.json").read_text())
    assert manifest["rows"] == 3
    assert summary["merged_rows"] == 3


def test_merge_rejects_conflicting_overlap(tmp_path):
    first = _create_snapshot(
        tmp_path,
        "snapshot-1",
        [{"timestamp": "2026-12-17T10:00:00Z", "coin": "ETH/EUR", "close": 100.0}],
        "2026-12-17T10:00:00Z",
    )
    second = _create_snapshot(
        tmp_path,
        "snapshot-2",
        [{"timestamp": "2026-12-17T10:00:00Z", "coin": "ETH/EUR", "close": 999.0}],
        "2026-12-17T10:00:00Z",
    )

    try:
        merge_training_snapshots([first, second], tmp_path / "merged")
    except ValueError as exc:
        assert "conflicting row" in str(exc)
    else:
        raise AssertionError("conflicting overlap was accepted")
    assert not (tmp_path / "merged").exists()


def test_merge_refuses_existing_output_without_override(tmp_path):
    first = _create_snapshot(
        tmp_path,
        "snapshot-1",
        [{"timestamp": "2026-12-17T10:00:00Z", "coin": "ETH/EUR", "close": 100.0}],
        "2026-12-17T10:00:00Z",
    )
    second = _create_snapshot(
        tmp_path,
        "snapshot-2",
        [{"timestamp": "2026-12-17T11:00:00Z", "coin": "ETH/EUR", "close": 101.0}],
        "2026-12-17T11:00:00Z",
    )

    merge_training_snapshots([first, second], tmp_path / "merged")

    try:
        merge_training_snapshots([first, second], tmp_path / "merged")
    except FileExistsError:
        pass
    else:
        raise AssertionError("existing merge output was overwritten")


def test_merge_cli_prints_summary(tmp_path, capsys):
    first = _create_snapshot(
        tmp_path,
        "snapshot-1",
        [{"timestamp": "2026-12-17T10:00:00Z", "coin": "ETH/EUR", "close": 100.0}],
        "2026-12-17T10:00:00Z",
    )
    second = _create_snapshot(
        tmp_path,
        "snapshot-2",
        [{"timestamp": "2026-12-17T11:00:00Z", "coin": "ETH/EUR", "close": 101.0}],
        "2026-12-17T11:00:00Z",
    )

    exit_code = main([
        "--snapshot", str(first),
        "--snapshot", str(second),
        "--output-dir", str(tmp_path / "merged"),
    ])

    assert exit_code == 0
    assert '"merged_rows"' in capsys.readouterr().out


def test_merge_cli_rejects_only_one_snapshot(tmp_path, capsys):
    first = _create_snapshot(
        tmp_path,
        "snapshot-1",
        [{"timestamp": "2026-12-17T10:00:00Z", "coin": "ETH/EUR", "close": 100.0}],
        "2026-12-17T10:00:00Z",
    )

    exit_code = main([
        "--snapshot", str(first),
        "--output-dir", str(tmp_path / "merged"),
    ])

    assert exit_code == 2
    assert "at least two --snapshot inputs" in capsys.readouterr().err


def test_merge_supports_three_snapshots(tmp_path):
    first = _create_snapshot(
        tmp_path,
        "snapshot-1",
        [{"timestamp": "2026-12-17T10:00:00Z", "coin": "ETH/EUR", "close": 100.0}],
        "2026-12-17T10:00:00Z",
    )
    second = _create_snapshot(
        tmp_path,
        "snapshot-2",
        [{"timestamp": "2026-12-17T11:00:00Z", "coin": "ETH/EUR", "close": 101.0}],
        "2026-12-17T11:00:00Z",
    )
    third = _create_snapshot(
        tmp_path,
        "snapshot-3",
        [{"timestamp": "2026-12-17T12:00:00Z", "coin": "ETH/EUR", "close": 102.0}],
        "2026-12-17T12:00:00Z",
    )

    result = merge_training_snapshots([first, second, third], tmp_path / "merged")

    assert result["source_count"] == 3
    assert result["merged_rows"] == 3
    assert result["snapshot_rows"] == [1, 1, 1]
