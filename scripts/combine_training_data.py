"""Combine historical Kraken candles with immutable recorder snapshots."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

import pandas as pd

from src.training_data_io import sha256_file, write_atomic_csv, write_atomic_json

COLUMNS = ("timestamp", "coin", "open", "high", "low", "close", "volume")
TIMEFRAMES = ("1h", "1d")


def _utc_timestamp_frame(df: pd.DataFrame) -> pd.DataFrame:
    if "timestamp" not in df.columns:
        raise ValueError("training data requires a timestamp column")
    out = df.copy()
    timestamps = pd.to_datetime(out["timestamp"], utc=True, errors="coerce")
    if timestamps.isna().any():
        raise ValueError("training data contains invalid timestamps")
    out["timestamp"] = timestamps
    return out


def _normalise_coin_column(out: pd.DataFrame) -> pd.DataFrame:
    if "coin" not in out.columns:
        if "symbol" not in out.columns:
            raise ValueError("training data requires coin or symbol column")
        out["coin"] = out["symbol"].astype(str).str.split("/", n=1).str[0]
    out["coin"] = out["coin"].astype("string").str.strip()
    if out["coin"].isna().any() or out["coin"].eq("").any():
        raise ValueError("training data contains empty coin symbols")
    return out


def _normalise_candle_columns(out: pd.DataFrame) -> pd.DataFrame:
    for column in ("open", "high", "low", "close", "volume"):
        if column not in out.columns:
            if column == "volume":
                out[column] = 0.0
            elif column in ("open", "high", "low") and "close" in out.columns:
                out[column] = out["close"]
            else:
                raise ValueError(f"training data requires {column} column")
        out[column] = pd.to_numeric(out[column], errors="coerce")
        values = out[column].to_numpy(dtype=float)
        if out[column].isna().any() or not bool(pd.Series(values).map(math.isfinite).all()):
            raise ValueError(f"training data contains invalid {column} values")
    if (out["close"] <= 0).any():
        raise ValueError("training data contains non-positive close values")
    return out


def _normalise_candle_frame(df: pd.DataFrame) -> pd.DataFrame:
    out = _utc_timestamp_frame(df)
    out = _normalise_coin_column(out)
    out = _normalise_candle_columns(out)

    duplicates = out.duplicated(["coin", "timestamp"], keep=False)
    if duplicates.any():
        raise ValueError("input contains duplicate coin/timestamp rows")

    return out[list(COLUMNS)].sort_values(["timestamp", "coin"]).reset_index(drop=True)


def _resample_candles(df: pd.DataFrame, timeframe: str) -> pd.DataFrame:
    if timeframe not in TIMEFRAMES:
        raise ValueError(f"unsupported timeframe: {timeframe}")
    out = _normalise_candle_frame(df)
    freq = "1h" if timeframe == "1h" else "1D"

    frames: list[pd.DataFrame] = []
    for coin, coin_frame in out.groupby("coin", sort=True):
        coin_frame = coin_frame.set_index("timestamp").sort_index()
        resampled = coin_frame[["open", "high", "low", "close", "volume"]].resample(freq)
        frame = pd.DataFrame({
            "open": resampled["open"].first(),
            "high": resampled["high"].max(),
            "low": resampled["low"].min(),
            "close": resampled["close"].last(),
            "volume": resampled["volume"].sum(),
        }).dropna(subset=["open", "high", "low", "close"])
        frame["coin"] = str(coin)
        frames.append(frame.reset_index().rename(columns={"index": "timestamp"}))

    if not frames:
        return pd.DataFrame(columns=COLUMNS)
    merged = pd.concat(frames, ignore_index=True)
    merged = merged[list(COLUMNS)].sort_values(["timestamp", "coin"]).reset_index(drop=True)
    if merged.duplicated(["coin", "timestamp"], keep=False).any():
        raise ValueError("resampling produced duplicate coin/timestamp rows")
    return merged


def _load_historical(path: Path) -> pd.DataFrame:
    if not path.is_file():
        raise FileNotFoundError(f"historical candle file not found: {path}")
    df = pd.read_csv(path)
    if "symbol" in df.columns:
        df = df.rename(columns={"symbol": "coin"})
    return df


def _load_snapshot(snapshot_dir: Path) -> pd.DataFrame:
    data_path = snapshot_dir / "training_data.csv"
    manifest_path = snapshot_dir / "snapshot_manifest.json"
    if not data_path.is_file():
        raise FileNotFoundError(f"snapshot data file not found: {data_path}")
    if not manifest_path.is_file():
        raise FileNotFoundError(f"snapshot manifest not found: {manifest_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected = manifest.get("snapshot_sha256")
    if not isinstance(expected, str) or not expected:
        raise ValueError(f"snapshot manifest has no snapshot_sha256: {manifest_path}")
    actual = sha256_file(data_path)
    if actual != expected:
        raise ValueError(f"snapshot checksum mismatch: {snapshot_dir}")
    return pd.read_csv(data_path)


def _row_conflict(left: pd.Series, right: pd.Series) -> bool:
    for column in ("open", "high", "low", "close", "volume"):
        left_value = float(left[column])
        right_value = float(right[column])
        scale = max(abs(left_value), abs(right_value), 1.0)
        if not math.isclose(left_value, right_value, rel_tol=1e-9, abs_tol=1e-9 * scale):
            return True
    return False


def _load_source_frames(
    historical_csv: Path,
    snapshot_dirs: list[Path] | tuple[Path, ...],
    timeframe: str,
) -> list[tuple[str, pd.DataFrame, str]]:
    historical = _resample_candles(_load_historical(historical_csv), timeframe)
    sources = [("historical", historical, sha256_file(historical_csv))]
    for snapshot in snapshot_dirs:
        frame = _resample_candles(_load_snapshot(snapshot), timeframe)
        sources.append((str(snapshot), frame, sha256_file(snapshot / "training_data.csv")))
    return sources


def _merge_source_frames(
    source_frames: list[tuple[str, pd.DataFrame, str]],
    *,
    prefer_snapshot_overlap: bool = False,
) -> tuple[pd.DataFrame, int, int]:
    merged = source_frames[0][1].copy()
    overlap_rows = 0
    duplicate_rows_dropped = 0

    for source_index, (_name, frame, _digest) in enumerate(source_frames[1:], start=1):
        left_index = merged.set_index(["coin", "timestamp"])
        right_index = frame.set_index(["coin", "timestamp"])
        overlap_keys = left_index.index.intersection(right_index.index)
        overlap_rows += len(overlap_keys)

        conflicts: list[str] = []
        for key in overlap_keys:
            left = left_index.loc[key]
            right = right_index.loc[key]
            if _row_conflict(left, right) and len(conflicts) < 5:
                conflicts.append(f"{key[0]}@{key[1]}")

        snapshot_may_replace_historical = prefer_snapshot_overlap and source_index == 1
        if conflicts and not snapshot_may_replace_historical:
            raise ValueError("conflicting source overlap row(s): " + ", ".join(conflicts))

        merged = pd.concat([merged, frame], ignore_index=True)
        keep = "last" if snapshot_may_replace_historical else "first"
        merged = merged.drop_duplicates(["coin", "timestamp"], keep=keep)

    if merged.empty:
        raise ValueError("combined training data is empty")

    merged = merged.sort_values(["timestamp", "coin"]).reset_index(drop=True)
    if merged.duplicated(["coin", "timestamp"], keep=False).any():
        raise ValueError("combined training data contains duplicate rows")
    return merged, overlap_rows, duplicate_rows_dropped


def combine_training_data(
    historical_csv: Path,
    snapshot_dirs: list[Path] | tuple[Path, ...],
    output_dir: Path,
    *,
    timeframe: str = "1d",
    allow_overwrite: bool = False,
    prefer_snapshot_overlap: bool = False,
) -> dict[str, Any]:
    """Resample historical and snapshot candles, deduplicate overlap, and write a manifest."""
    snapshots = [Path(path) for path in snapshot_dirs]
    if not snapshots:
        raise ValueError("at least one --snapshot input is required")

    csv_path = output_dir / "training_data.csv"
    manifest_path = output_dir / "combined_manifest.json"
    summary_path = output_dir / "combined_summary.json"
    if not allow_overwrite and any(path.exists() for path in (csv_path, manifest_path, summary_path)):
        raise FileExistsError(f"combined training data already exists: {output_dir}")

    source_frames = _load_source_frames(historical_csv, snapshots, timeframe)
    merged, overlap_rows, duplicate_rows_dropped = _merge_source_frames(source_frames, prefer_snapshot_overlap=prefer_snapshot_overlap)

    output_dir.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "kind": "combined_historical_training_data",
        "timeframe": timeframe,
        "source_count": len(source_frames),
        "sources": [
            {"path": name, "sha256": digest, "rows": len(frame)}
            for name, frame, digest in source_frames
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
        "timeframe": timeframe,
        "source_count": len(source_frames),
        "rows": len(merged),
        "overlap_rows": overlap_rows,
        "duplicate_rows_dropped": duplicate_rows_dropped,
        "output": str(output_dir),
    }

    backups: dict[Path, Path | None] = {
        path: _backup_target(path) if path.exists() else None
        for path in (csv_path, manifest_path, summary_path)
    }
    try:
        write_atomic_csv(csv_path, merged)
        manifest["snapshot_sha256"] = sha256_file(csv_path)
        summary["combined_sha256"] = manifest["snapshot_sha256"]
        write_atomic_json(manifest_path, manifest)
        write_atomic_json(summary_path, summary)
    except BaseException:
        for path in (csv_path, manifest_path, summary_path):
            path.unlink(missing_ok=True)
            backup = backups[path]
            if backup is not None:
                os.replace(backup, path)
        raise
    finally:
        for backup in backups.values():
            if backup is not None:
                backup.unlink(missing_ok=True)

    return summary


def _backup_target(path: Path) -> Path:
    descriptor, backup_name = tempfile.mkstemp(prefix=f".{path.name}.backup.", dir=path.parent)
    os.close(descriptor)
    backup = Path(backup_name)
    backup.unlink()
    os.replace(path, backup)
    return backup


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--historical-csv", required=True, type=Path)
    parser.add_argument("--snapshot", action="append", required=True, type=Path)
    parser.add_argument("--timeframe", choices=TIMEFRAMES, default="1d")
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--allow-overwrite", action="store_true")
    parser.add_argument("--prefer-snapshot-overlap", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        summary = combine_training_data(
            args.historical_csv,
            args.snapshot,
            args.output_dir,
            timeframe=args.timeframe,
            allow_overwrite=args.allow_overwrite,
            prefer_snapshot_overlap=args.prefer_snapshot_overlap,
        )
    except (OSError, ValueError, json.JSONDecodeError, pd.errors.ParserError) as exc:
        print(f"combined training data failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
