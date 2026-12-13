"""Create an immutable, checksummed snapshot of training market data."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

import pandas as pd

from src.train_catboost_model import load_data, validate_training_data


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _parse_cutoff(value: str) -> pd.Timestamp:
    parsed = pd.to_datetime(value, utc=True, errors="coerce")
    if pd.isna(parsed):
        raise ValueError("cutoff must be a valid ISO-8601 timestamp")
    return pd.Timestamp(parsed).tz_convert("UTC").tz_localize(None)


def _write_atomic_csv(path: Path, df: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as output:
            df.to_csv(output, index=False)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _write_atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(payload, output, indent=2, sort_keys=True, allow_nan=False)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _snapshot_bounds(df: pd.DataFrame) -> dict[str, Any]:
    bounds: dict[str, Any] = {
        "rows": len(df),
        "coins": sorted(df["coin"].astype(str).unique().tolist()),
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

    cutoff_timestamp = _parse_cutoff(cutoff)
    df = validate_training_data(load_data(str(data_path)))
    if "timestamp" not in df.columns:
        raise ValueError("training data requires a timestamp column")

    df = df.loc[df["timestamp"] <= cutoff_timestamp].copy()
    if df.empty:
        raise ValueError("training data is empty after applying the cutoff")

    if "coin" in df.columns:
        df = df.sort_values(["timestamp", "coin"]).reset_index(drop=True)
    else:
        df = df.sort_values(["timestamp"]).reset_index(drop=True)

    source_sha256 = _sha256_file(data_path)
    output_dir.mkdir(parents=True, exist_ok=True)
    _write_atomic_csv(snapshot_csv, df)

    manifest: dict[str, Any] = {
        "cutoff": cutoff_timestamp.isoformat(),
        "source_path": str(data_path),
        "source_sha256": source_sha256,
        "snapshot_sha256": _sha256_file(snapshot_csv),
        "snapshot_path": str(snapshot_csv),
        **_snapshot_bounds(df),
    }
    _write_atomic_json(manifest_path, manifest)
    return manifest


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
