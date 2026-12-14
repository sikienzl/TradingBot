"""Shared immutable-I/O operations for training market data."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

import pandas as pd


def sha256_file(path: str | Path) -> str:
    """Return the SHA-256 checksum of a file without loading it into memory."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def parse_utc_cutoff(value: str) -> pd.Timestamp:
    """Parse an inclusive cutoff and normalize it to a UTC-aware timestamp."""
    parsed = pd.to_datetime(value, utc=True, errors="coerce")
    if pd.isna(parsed):
        raise ValueError("cutoff must be a valid ISO-8601 timestamp")
    return pd.Timestamp(parsed).tz_convert("UTC")


def load_validated_training_data(data_path: str | Path) -> pd.DataFrame:
    """Load and validate a training CSV through the canonical training loader."""
    from src.train_catboost_model import load_data, validate_training_data

    return validate_training_data(load_data(str(data_path)))


def apply_inclusive_cutoff(
    df: pd.DataFrame,
    cutoff: pd.Timestamp,
) -> pd.DataFrame:
    """Apply an inclusive cutoff to a timestamped frame."""
    if "timestamp" not in df.columns:
        raise ValueError("training data requires a timestamp column")
    normalized_cutoff = cutoff
    if normalized_cutoff.tz is not None:
        normalized_cutoff = normalized_cutoff.tz_convert("UTC").tz_localize(None)
    return df.loc[df["timestamp"] <= normalized_cutoff].copy()


def write_atomic_csv(path: str | Path, df: pd.DataFrame) -> None:
    """Atomically write a CSV, preserving no partial target on failure."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", dir=target.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as output:
            df.to_csv(output, index=False)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def write_atomic_json(path: str | Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON, preserving no partial target on failure."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", dir=target.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(payload, output, indent=2, sort_keys=True, allow_nan=False)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
