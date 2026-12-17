"""Merge two immutable training snapshots without modifying either input."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

import pandas as pd

from src.training_data_io import (
    load_validated_training_data,
    sha256_file,
    write_atomic_csv,
    write_atomic_json,
)


def _verify_snapshot(snapshot_dir: Path) -> tuple[pd.DataFrame, dict[str, Any]]:
    csv_path = snapshot_dir / "training_data.csv"
    manifest_path = snapshot_dir / "snapshot_manifest.json"
    if not csv_path.is_file():
        raise FileNotFoundError(f"snapshot data file not found: {csv_path}")
    if not manifest_path.is_file():
        raise FileNotFoundError(f"snapshot manifest not found: {manifest_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected = manifest.get("snapshot_sha256")
    if not isinstance(expected, str) or not expected:
        raise ValueError(f"snapshot manifest has no snapshot_sha256: {manifest_path}")
    actual = sha256_file(csv_path)
    if actual != expected:
        raise ValueError(f"snapshot checksum mismatch: {snapshot_dir}")

    df = load_validated_training_data(csv_path)
    if "coin" not in df.columns:
        raise ValueError(f"snapshot has no coin column: {csv_path}")
    if "timestamp" not in df.columns:
        raise ValueError(f"snapshot has no timestamp column: {csv_path}")
    if df.duplicated(["coin", "timestamp"], keep=False).any():
        raise ValueError(f"snapshot contains duplicate coin/timestamp rows: {snapshot_dir}")
    return df, manifest


def _merge_frames(first: pd.DataFrame, second: pd.DataFrame) -> tuple[pd.DataFrame, int, int]:
    """Merge snapshots, rejecting duplicate keys with conflicting data."""
    key_columns = ["coin", "timestamp"]
    columns = sorted((set(first.columns) | set(second.columns)) - set(key_columns))

    first_indexed = first.set_index(key_columns)
    second_indexed = second.set_index(key_columns)
    overlap_keys = first_indexed.index.intersection(second_indexed.index)

    conflict_count = 0
    conflict_examples: list[str] = []
    for key in overlap_keys:
        left = first_indexed.loc[key].reindex(columns)
        right = second_indexed.loc[key].reindex(columns)
        left_row = left.to_dict()
        right_row = right.to_dict()
        if left_row != right_row:
            conflict_count += 1
            if len(conflict_examples) < 5:
                conflict_examples.append(f"{key[0]}@{key[1]}")

    if conflict_count:
        examples = ", ".join(conflict_examples)
        raise ValueError(
            f"snapshot overlap contains {conflict_count} conflicting row(s): {examples}"
        )

    merged = (
        pd.concat([first, second], ignore_index=True)
        .drop_duplicates(key_columns, keep="first")
        .sort_values(["timestamp", "coin"])
        .reset_index(drop=True)
    )
    overlap_rows = len(overlap_keys)
    return merged, overlap_rows, overlap_rows


def merge_training_snapshots(
    snapshot_paths: list[Path] | tuple[Path, ...],
    output_dir: Path,
    *,
    allow_overwrite: bool = False,
) -> dict[str, Any]:
    """Create an immutable snapshot from at least two input snapshots."""
    snapshots = _prepare_snapshot_inputs(snapshot_paths)

    csv_path = output_dir / "training_data.csv"
    manifest_path = output_dir / "snapshot_manifest.json"
    summary_path = output_dir / "merge_summary.json"
    if not allow_overwrite and any(path.exists() for path in (csv_path, manifest_path, summary_path)):
        raise FileExistsError(f"merged snapshot already exists: {output_dir}")

    verified: list[tuple[pd.DataFrame, dict[str, Any]]] = []
    for snapshot in snapshots:
        verified.append(_verify_snapshot(snapshot))

    merged = verified[0][0]
    overlap_rows = 0
    duplicate_rows_dropped = 0
    for frame, _manifest in verified[1:]:
        merged, overlap, duplicate = _merge_frames(merged, frame)
        overlap_rows += overlap
        duplicate_rows_dropped += duplicate

    output_dir.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "kind": "merged_training_snapshot",
        "source_count": len(snapshots),
        "snapshots": [
            {
                "path": str(snapshot),
                "snapshot_sha256": verified[index][1].get("snapshot_sha256"),
                "rows": len(verified[index][0]),
            }
            for index, snapshot in enumerate(snapshots)
        ],
        "rows": len(merged),
        "coins": sorted(merged["coin"].astype(str).unique().tolist()),
        "first_timestamp": merged["timestamp"].min().isoformat(),
        "last_timestamp": merged["timestamp"].max().isoformat(),
        "overlap_rows": overlap_rows,
        "duplicate_rows_dropped": duplicate_rows_dropped,
        "snapshot_sha256": "",
        "snapshot_path": str(csv_path),
    }

    summary: dict[str, Any] = {
        "read_only": False,
        "status": "ok",
        "source_count": len(snapshots),
        "snapshot_rows": [len(frame) for frame, _manifest in verified],
        "snapshots": [str(snapshot) for snapshot in snapshots],
        "overlap_rows": overlap_rows,
        "duplicate_rows_dropped": duplicate_rows_dropped,
        "merged_rows": len(merged),
        "added_rows": len(merged) - len(verified[0][0]),
        "output": str(output_dir),
    }

    _write_merge_outputs(
        csv_path,
        manifest_path,
        summary_path,
        merged,
        manifest,
        summary,
    )
    return summary


def _prepare_snapshot_inputs(snapshot_paths: list[Path] | tuple[Path, ...]) -> list[Path]:
    snapshots = [Path(path) for path in snapshot_paths]
    if len(snapshots) < 2:
        raise ValueError("at least two --snapshot inputs are required")
    if len(set(snapshots)) != len(snapshots):
        raise ValueError("duplicate --snapshot inputs are not allowed")
    return snapshots


def _write_merge_outputs(
    csv_path: Path,
    manifest_path: Path,
    summary_path: Path,
    merged: pd.DataFrame,
    manifest: dict[str, Any],
    summary: dict[str, Any],
) -> None:
    targets = (csv_path, manifest_path, summary_path)
    backups: dict[Path, Path | None] = {
        target: _backup_target(target) if target.exists() else None
        for target in targets
    }
    try:
        write_atomic_csv(csv_path, merged)
        manifest["snapshot_sha256"] = sha256_file(csv_path)
        summary["merged_sha256"] = manifest["snapshot_sha256"]
        write_atomic_json(manifest_path, manifest)
        write_atomic_json(summary_path, summary)
    except BaseException:
        for target in targets:
            target.unlink(missing_ok=True)
            backup = backups[target]
            if backup is not None:
                os.replace(backup, target)
        raise
    finally:
        for backup in backups.values():
            if backup is not None:
                backup.unlink(missing_ok=True)


def _backup_target(path: Path) -> Path:
    descriptor, backup_name = tempfile.mkstemp(prefix=f".{path.name}.backup.", dir=path.parent)
    os.close(descriptor)
    backup = Path(backup_name)
    backup.unlink()
    os.replace(path, backup)
    return backup


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--snapshot",
        action="append",
        required=True,
        type=Path,
        help="Input snapshot directory; repeat at least twice",
    )
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--allow-overwrite", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if len(args.snapshot) < 2:
        print(
            "training snapshot merge failed: at least two --snapshot inputs are required",
            file=sys.stderr,
        )
        return 2
    try:
        result = merge_training_snapshots(
            args.snapshot,
            args.output_dir,
            allow_overwrite=args.allow_overwrite,
        )
    except (OSError, ValueError, json.JSONDecodeError, pd.errors.ParserError) as exc:
        print(f"training snapshot merge failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
