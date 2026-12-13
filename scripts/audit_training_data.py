"""Read-only audit and snapshot report for training market data."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import pandas as pd

from src.train_catboost_model import (
    add_features,
    create_profit_labels,
    load_data,
    validate_training_data,
)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _cutoff_timestamp(value: str | None) -> pd.Timestamp | None:
    if value is None:
        return None
    parsed = pd.to_datetime(value, utc=True, errors="coerce")
    if pd.isna(parsed):
        raise ValueError("cutoff must be a valid ISO-8601 timestamp")
    return pd.Timestamp(parsed)


def _per_coin_stats(df: pd.DataFrame) -> dict[str, dict[str, Any]]:
    stats: dict[str, dict[str, Any]] = {}
    for coin, rows in df.groupby("coin", sort=True):
        stats[str(coin)] = {
            "rows": int(len(rows)),
            "first_timestamp": (
                rows["timestamp"].min().isoformat()
                if "timestamp" in rows.columns
                else None
            ),
            "last_timestamp": (
                rows["timestamp"].max().isoformat()
                if "timestamp" in rows.columns
                else None
            ),
            "close_min": (
                float(rows["close"].min()) if "close" in rows.columns else None
            ),
            "close_max": (
                float(rows["close"].max()) if "close" in rows.columns else None
            ),
        }
    return stats


def audit_training_data(
    data_path: Path,
    *,
    cutoff: str | None = None,
    horizon: int = 6,
) -> dict[str, Any]:
    """Create a JSON-serializable report without writing or changing the source."""
    if not data_path.is_file():
        raise FileNotFoundError(f"training data file not found: {data_path}")
    if horizon <= 0:
        raise ValueError("horizon must be positive")

    source_sha256 = _sha256_file(data_path)
    df = validate_training_data(load_data(str(data_path)))
    cutoff_timestamp = _cutoff_timestamp(cutoff)
    if cutoff_timestamp is not None:
        if "timestamp" not in df.columns:
            raise ValueError("cutoff requires a timestamp column")
        df = df.loc[df["timestamp"] <= cutoff_timestamp.tz_localize(None)].copy()

    if df.empty:
        raise ValueError("training data is empty after applying the cutoff")

    errors: list[str] = []
    if "timestamp" not in df.columns:
        errors.append("timestamp column is missing")
    if "close" not in df.columns:
        errors.append("close column is missing")
    if "coin" not in df.columns:
        errors.append("coin column is missing")

    label_counts: dict[str, int] = {}
    if not errors:
        labelled = create_profit_labels(add_features(df), horizon=horizon)
        labelled = labelled.dropna(subset=["future_net_return", "label"])
        label_counts = {
            str(label): int(count)
            for label, count in labelled["label"].value_counts().sort_index().items()
        }

    report = {
        "read_only": True,
        "status": "ok" if not errors else "error",
        "data_path": str(data_path),
        "source_sha256": source_sha256,
        "cutoff": cutoff_timestamp.isoformat() if cutoff_timestamp is not None else None,
        "rows": int(len(df)),
        "horizon": horizon,
        "per_coin": _per_coin_stats(df),
        "label_counts": label_counts,
        "errors": errors,
    }
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-path", required=True, type=Path)
    parser.add_argument("--cutoff", default=None, help="Inclusive ISO-8601 cutoff")
    parser.add_argument("--horizon", type=int, default=6)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        report = audit_training_data(
            args.data_path,
            cutoff=args.cutoff,
            horizon=args.horizon,
        )
    except (OSError, ValueError, pd.errors.ParserError) as exc:
        print(f"training data audit failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
