"""Create an immutable, checksummed snapshot of training market data."""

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
    apply_inclusive_cutoff,
    load_validated_training_data,
    parse_utc_cutoff,
    sha256_file,
    write_atomic_csv,
    write_atomic_json,
)


def _snapshot_bounds(df: pd.DataFrame) -> dict[str, Any]:
    bounds: dict[str, Any] = {
        "rows": len(df),
        "coins": (
            sorted(df["coin"].astype(str).unique().tolist())
            if "coin" in df.columns
            else []
        ),
        "first_timestamp": None,
        "last_timestamp": None,
    }
    if "timestamp" in df.columns:
        bounds["first_timestamp"] = df["timestamp"].min().isoformat()
        bounds["last_timestamp"] = df["timestamp"].max().isoformat()
    return bounds


def create_training_snapshot(
    data_path: Path,
    output_dir: Path,
    *,
    cutoff: str,
    allow_overwrite: bool = False,
) -> dict[str, Any]:
    """Create a checksum-backed training CSV snapshot and JSON manifest."""
    if not data_path.is_file():
        raise FileNotFoundError(f"training data file not found: {data_path}")
    snapshot_csv = output_dir / "training_data.csv"
    manifest_path = output_dir / "snapshot_manifest.json"
    if not allow_overwrite and (snapshot_csv.exists() or manifest_path.exists()):
        raise FileExistsError(f"snapshot already exists: {output_dir}")

    cutoff_timestamp = parse_utc_cutoff(cutoff)
    df = load_validated_training_data(str(data_path))
    if "timestamp" not in df.columns:
        raise ValueError("training data requires a timestamp column")

    df = apply_inclusive_cutoff(df, cutoff_timestamp)
    if df.empty:
        raise ValueError("training data is empty after applying the cutoff")

    if "coin" in df.columns:
        df = df.sort_values(["timestamp", "coin"]).reset_index(drop=True)
    else:
        df = df.sort_values(["timestamp"]).reset_index(drop=True)

    source_sha256 = sha256_file(data_path)
    output_dir.mkdir(parents=True, exist_ok=True)

    manifest: dict[str, Any] = {
        "cutoff": cutoff_timestamp.isoformat(),
        "source_path": str(data_path),
        "source_sha256": source_sha256,
        "snapshot_sha256": "",
        "snapshot_path": str(snapshot_csv),
        **_snapshot_bounds(df),
    }

    _write_snapshot_pair(snapshot_csv, df, manifest_path, manifest)

    return manifest


def _write_snapshot_pair(
    snapshot_csv: Path,
    df: pd.DataFrame,
    manifest_path: Path,
    manifest: dict[str, Any],
) -> None:
    csv_backup: Path | None = None
    manifest_backup: Path | None = None
    try:
        csv_backup = _backup_target(snapshot_csv)
        manifest_backup = _backup_target(manifest_path)
        write_atomic_csv(snapshot_csv, df)
        manifest["snapshot_sha256"] = sha256_file(snapshot_csv)
        write_atomic_json(manifest_path, manifest)
    except BaseException:
        snapshot_csv.unlink(missing_ok=True)
        manifest_path.unlink(missing_ok=True)
        if csv_backup is not None:
            os.replace(csv_backup, snapshot_csv)
        if manifest_backup is not None:
            os.replace(manifest_backup, manifest_path)
        raise
    finally:
        if csv_backup is not None:
            csv_backup.unlink(missing_ok=True)
        if manifest_backup is not None:
            manifest_backup.unlink(missing_ok=True)


def _backup_target(path: Path) -> Path | None:
    if not path.exists():
        return None
    descriptor, backup_name = tempfile.mkstemp(
        prefix=f".{path.name}.backup.", dir=path.parent
    )
    os.close(descriptor)
    backup = Path(backup_name)
    backup.unlink()
    os.replace(path, backup)
    return backup


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-path", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--cutoff", required=True, help="Inclusive ISO-8601 cutoff")
    parser.add_argument("--allow-overwrite", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        manifest = create_training_snapshot(
            args.data_path,
            args.output_dir,
            cutoff=args.cutoff,
            allow_overwrite=args.allow_overwrite,
        )
    except (OSError, ValueError, pd.errors.ParserError) as exc:
        print(f"training snapshot failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(manifest, indent=2, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
