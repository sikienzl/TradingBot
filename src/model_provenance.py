"""Provenance contract for a bundled CatBoost model directory.

Every release profile loads its optional tabular model from
``model/catboost_trading_model`` (``TABULAR_MODEL_PATH``). The release workflow
used to copy that directory with ``cp -r`` and no check, so a model whose
metadata predated the paired-release contract in :mod:`src.model_release` shipped
silently: it still ran, because :mod:`src.predict_catboost` only reads
``features``, ``label_map`` and the two thresholds, while
``scripts/manage_model_release.py promote`` could never accept it. That is the
drift this module closes: a bundled model must carry the same provenance evidence
the release CLI insists on, so packaging cannot ship a model whose training run
is unverifiable.

The field names and messages mirror :mod:`src.model_release` on purpose so an
operator meets one vocabulary in both places, and the module stays stdlib-only so
the release workflow and the release-tooling test job can run it without the bot
dependencies. ``tests/test_model_provenance.py`` pins the shared constants
against :mod:`src.model_release` so the two cannot drift apart.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from src.model_release import PROVENANCE_KEYS, REQUIRED_VALIDATION_METRICS

# The feature contracts this repository trains for. A bundled single-node model
# uses "general"; a paired CPU/Hailo release uses "hailo".
FEATURE_CONTRACTS: tuple[str, ...] = ("general", "hailo")
# A CPU model directory holds exactly these two files, matching the staged
# layout of a paired release (src.model_release.EXPECTED_ARTIFACTS).
MODEL_FILE = "catboost_model.cbm"
METADATA_FILE = "metadata.json"
# Thresholds CatBoostTradingPredictor would otherwise default, silently changing
# decision behaviour for a model tuned on different values.
THRESHOLD_KEYS: tuple[str, ...] = (
    "recommended_confidence_threshold",
    "margin_threshold",
)

_SHA256 = re.compile(r"^[a-f0-9]{64}$")


def read_metadata(path: Path) -> dict[str, Any]:
    """Return ``path`` as a JSON object, raising when it is not one."""
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise TypeError(f"Model metadata must be a JSON object: {path}")
    return data


def _provenance_block(metadata: dict[str, Any]) -> dict[str, Any]:
    """Provenance of one side, normalised over both trainer shapes.

    The CatBoost trainer keeps provenance at the top level of its metadata, the
    Hailo trainer nests it under ``data_provenance``; both are accepted here, as
    in ``src.model_release._provenance``.
    """
    raw = metadata.get("data_provenance")
    return dict(raw) if isinstance(raw, dict) else {}


def _check_feature_contract(metadata: dict[str, Any], problems: list[str]) -> None:
    contract = metadata.get("feature_contract")
    if contract not in FEATURE_CONTRACTS:
        options = " or ".join(f"'{name}'" for name in FEATURE_CONTRACTS)
        problems.append(f"metadata.json is missing a feature_contract of {options}")


def _check_features(metadata: dict[str, Any], problems: list[str]) -> None:
    features = metadata.get("features")
    if not isinstance(features, list) or not features:
        problems.append("metadata.json is missing its feature list")
        return
    if not all(isinstance(feature, str) and feature for feature in features):
        problems.append("metadata.json has an invalid feature list")


def _check_label_map(metadata: dict[str, Any], problems: list[str]) -> None:
    label_map = metadata.get("label_map")
    if not isinstance(label_map, dict) or not label_map:
        problems.append("metadata.json is missing its label map")


def _check_training_hash(metadata: dict[str, Any], problems: list[str]) -> None:
    block = _provenance_block(metadata)
    value = metadata.get("training_data_sha256", block.get("training_data_sha256"))
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        problems.append(
            "metadata.json must include a SHA-256 training_data_sha256 of the "
            "training data this model was fitted on"
        )


def _check_provenance(metadata: dict[str, Any], problems: list[str]) -> None:
    block = _provenance_block(metadata)
    missing = [
        key
        for key in PROVENANCE_KEYS
        if block.get(key) is None and metadata.get(key) is None
    ]
    if missing:
        problems.append(
            "metadata.json is missing training provenance: " + ", ".join(missing)
        )


def _check_validation(metadata: dict[str, Any], problems: list[str]) -> None:
    validation = metadata.get("validation")
    if not isinstance(validation, dict) or not validation:
        problems.append("metadata.json is missing validation results")
        return
    missing = [metric for metric in REQUIRED_VALIDATION_METRICS if metric not in validation]
    if missing:
        problems.append(
            "metadata.json validation results are missing: " + ", ".join(missing)
        )


def _check_thresholds(metadata: dict[str, Any], problems: list[str]) -> None:
    for key in THRESHOLD_KEYS:
        value = metadata.get(key)
        if isinstance(value, bool) or not isinstance(value, int | float):
            problems.append(f"metadata.json is missing a numeric {key}")


def check_metadata(metadata: dict[str, Any]) -> list[str]:
    """Return every provenance-contract problem in one model metadata mapping."""
    problems: list[str] = []
    _check_feature_contract(metadata, problems)
    _check_features(metadata, problems)
    _check_label_map(metadata, problems)
    _check_training_hash(metadata, problems)
    _check_provenance(metadata, problems)
    _check_validation(metadata, problems)
    _check_thresholds(metadata, problems)
    return problems


def check_model_dir(model_dir: str | Path) -> list[str]:
    """Return every problem that makes ``model_dir`` unpublishable in a release."""
    directory = Path(model_dir)
    if not directory.is_dir():
        return [f"Model directory is missing: {directory}"]
    problems: list[str] = []
    model_file = directory / MODEL_FILE
    if not model_file.is_file() or model_file.stat().st_size <= 0:
        problems.append(f"{MODEL_FILE} must be a non-empty file: {model_file}")
    metadata_path = directory / METADATA_FILE
    if not metadata_path.is_file():
        problems.append(f"{METADATA_FILE} is missing: {metadata_path}")
        return problems
    try:
        metadata = read_metadata(metadata_path)
    except (OSError, TypeError, ValueError) as exc:
        problems.append(f"{METADATA_FILE} could not be read: {exc}")
        return problems
    problems.extend(check_metadata(metadata))
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify a bundled CatBoost model directory against the "
        "model release provenance contract."
    )
    parser.add_argument(
        "model_dir",
        nargs="?",
        default="model/catboost_trading_model",
        help="CPU model directory to verify (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    problems = check_model_dir(args.model_dir)
    if problems:
        print(f"Model provenance contract failed for {args.model_dir}:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    print(f"Model provenance contract verified for {args.model_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
