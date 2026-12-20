"""Tests for the bundled-model provenance contract (``src.model_provenance``).

The release workflow stages ``model/catboost_trading_model`` only when the
directory is tracked in git, and it must refuse to publish a model that
``scripts/manage_model_release.py promote`` could never accept. These tests pin
the contract itself, the shared constants against :mod:`src.model_release`, and
the documented rules_only fallback that a release without a model produces.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from src.bot_bootstrap import load_tabular_predictor
from src.model_provenance import (
    METADATA_FILE,
    MODEL_FILE,
    check_metadata,
    check_model_dir,
    main,
    read_metadata,
)
from src.model_release import PROVENANCE_KEYS, REQUIRED_VALIDATION_METRICS


def conformant_metadata(**overrides: object) -> dict[str, object]:
    """Metadata in the shape ``src.train_catboost_model`` writes."""
    metadata: dict[str, object] = {
        "feature_contract": "general",
        "features": ["rsi", "macd", "atr_14"],
        "label_map": {"verkaufen": 0, "halten": 1, "kaufen": 2},
        "training_data_sha256": "a" * 64,
        "label_horizon": 6,
        "train_rows": 3000,
        "validation_rows": 1000,
        "validation": {
            "rows": 1000,
            "accuracy": 0.71,
            "macro_f1": 0.55,
            "threshold_macro_f1": 0.61,
            "threshold_coverage": 0.42,
        },
        "recommended_confidence_threshold": 0.45,
        "margin_threshold": 0.03,
    }
    metadata.update(overrides)
    return metadata


def write_model_dir(
    tmp_path: Path, metadata: dict[str, object] | str | None = None
) -> Path:
    """Create a model directory with ``metadata`` written verbatim when given."""
    model_dir = tmp_path / "catboost_trading_model"
    model_dir.mkdir()
    (model_dir / MODEL_FILE).write_bytes(b"cpu model")
    if isinstance(metadata, str):
        (model_dir / METADATA_FILE).write_text(metadata, encoding="utf-8")
    elif metadata is not None:
        (model_dir / METADATA_FILE).write_text(
            json.dumps(metadata, indent=2), encoding="utf-8"
        )
    return model_dir


class _Config:
    use_tabular_model = True
    tabular_model_backend = "catboost"
    tabular_model_path = "model/catboost_trading_model"
    tabular_research_signal_path = "data/research_signal_latest.json"


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(f"{record.levelname}|{record.getMessage()}")


@pytest.fixture()
def logger() -> logging.Logger:
    log = logging.getLogger("test-model-provenance")
    log.handlers.clear()
    log.setLevel(logging.INFO)
    log.propagate = False
    handler = _Records()
    log.addHandler(handler)
    log._records = handler  # type: ignore[attr-defined]
    yield log
    log.handlers.clear()


def _records(logger: logging.Logger) -> list[str]:
    return logger._records.records  # type: ignore[attr-defined]


def test_contract_constants_match_the_release_module() -> None:
    """The packaging gate and the release CLI must speak one vocabulary."""
    from src import model_provenance

    assert model_provenance.REQUIRED_VALIDATION_METRICS == REQUIRED_VALIDATION_METRICS
    assert model_provenance.PROVENANCE_KEYS == PROVENANCE_KEYS


def test_conformant_metadata_has_no_problems() -> None:
    assert check_metadata(conformant_metadata()) == []


def test_hailo_feature_contract_is_accepted() -> None:
    assert check_metadata(conformant_metadata(feature_contract="hailo")) == []


def test_nested_data_provenance_is_accepted() -> None:
    """``src.train_hailo_model`` nests provenance under ``data_provenance``."""
    metadata = conformant_metadata()
    nested = {
        key: metadata[key] for key in ("training_data_sha256", *PROVENANCE_KEYS)
    }
    metadata.pop("training_data_sha256")
    for key in ("label_horizon", "train_rows", "validation_rows"):
        metadata.pop(key)
    metadata["data_provenance"] = nested
    assert check_metadata(metadata) == []


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"feature_contract": "other"}, "missing a feature_contract"),
        ({"feature_contract": None}, "missing a feature_contract"),
        ({"features": []}, "missing its feature list"),
        ({"features": "rsi"}, "missing its feature list"),
        ({"features": ["rsi", ""]}, "invalid feature list"),
        ({"label_map": {}}, "missing its label map"),
        ({"training_data_sha256": "nope"}, "SHA-256 training_data_sha256"),
        ({"training_data_sha256": None}, "SHA-256 training_data_sha256"),
        ({"label_horizon": None}, "missing training provenance: label_horizon"),
        ({"train_rows": None}, "missing training provenance: train_rows"),
        ({"validation_rows": None}, "missing training provenance: validation_rows"),
        ({"validation": {}}, "missing validation results"),
        ({"validation": None}, "missing validation results"),
        ({"margin_threshold": None}, "missing a numeric margin_threshold"),
        ({"recommended_confidence_threshold": "0.45"}, "missing a numeric"),
        ({"recommended_confidence_threshold": True}, "missing a numeric"),
    ],
)
def test_each_broken_field_is_reported(overrides: dict[str, object], expected: str) -> None:
    metadata = conformant_metadata(**overrides)
    problems = check_metadata(metadata)
    assert problems, f"{overrides} must be rejected"
    assert any(expected in problem for problem in problems), problems


def test_incomplete_validation_lists_every_missing_metric() -> None:
    metadata = conformant_metadata(
        validation={"rows": 1000, "accuracy": 0.71},
    )
    problems = check_metadata(metadata)
    assert len(problems) == 1
    for metric in REQUIRED_VALIDATION_METRICS:
        if metric not in ("rows", "accuracy"):
            assert metric in problems[0]


def test_legacy_metadata_is_rejected_with_every_gap() -> None:
    """The shape the removed bundled model shipped: thresholds only."""
    legacy = {
        "features": ["rsi", "macd"],
        "label_map": {"verkaufen": 0, "halten": 1, "kaufen": 2},
        "class_weights": [1.0, 1.0, 1.0],
        "recommended_confidence_threshold": 0.4,
        "recommended_confidence_threshold_stats": {"macro_f1": 0.47},
        "margin_threshold": 0.03,
    }
    problems = check_metadata(legacy)
    joined = "\n".join(problems)
    for expected in (
        "feature_contract",
        "training_data_sha256",
        "missing training provenance",
        "missing validation results",
    ):
        assert expected in joined, joined


def test_model_dir_accepts_a_complete_pair(tmp_path: Path) -> None:
    model_dir = write_model_dir(tmp_path, conformant_metadata())
    assert check_model_dir(model_dir) == []
    assert read_metadata(model_dir / METADATA_FILE)["feature_contract"] == "general"


def test_model_dir_missing_is_reported(tmp_path: Path) -> None:
    assert check_model_dir(tmp_path / "nope") == [
        f"Model directory is missing: {tmp_path / 'nope'}"
    ]


def test_model_dir_without_metadata_stops_early(tmp_path: Path) -> None:
    model_dir = tmp_path / "catboost_trading_model"
    model_dir.mkdir()
    problems = check_model_dir(model_dir)
    assert problems == [
        f"{MODEL_FILE} must be a non-empty file: {model_dir / MODEL_FILE}",
        f"{METADATA_FILE} is missing: {model_dir / METADATA_FILE}",
    ]


def test_model_dir_rejects_empty_model_file(tmp_path: Path) -> None:
    model_dir = write_model_dir(tmp_path, conformant_metadata())
    (model_dir / MODEL_FILE).write_bytes(b"")
    problems = check_model_dir(model_dir)
    assert problems == [f"{MODEL_FILE} must be a non-empty file: {model_dir / MODEL_FILE}"]


def test_model_dir_rejects_malformed_metadata(tmp_path: Path) -> None:
    model_dir = write_model_dir(tmp_path, "{ not json")
    problems = check_model_dir(model_dir)
    assert len(problems) == 1
    assert problems[0].startswith(f"{METADATA_FILE} could not be read: ")


def test_model_dir_rejects_non_object_metadata(tmp_path: Path) -> None:
    model_dir = write_model_dir(tmp_path, "[]")
    problems = check_model_dir(model_dir)
    assert problems == [
        (
            f"{METADATA_FILE} could not be read: Model metadata must be a JSON object: "
            f"{model_dir / METADATA_FILE}"
        )
    ]


def test_model_dir_reports_metadata_problems(tmp_path: Path) -> None:
    model_dir = write_model_dir(tmp_path, conformant_metadata(validation=None))
    problems = check_model_dir(model_dir)
    assert problems == ["metadata.json is missing validation results"]


def test_cli_verifies_a_conformant_directory(tmp_path: Path, capsys) -> None:
    model_dir = write_model_dir(tmp_path, conformant_metadata())
    assert main([str(model_dir)]) == 0
    assert "verified" in capsys.readouterr().out


def test_cli_fails_and_explains_a_legacy_directory(tmp_path: Path, capsys) -> None:
    model_dir = write_model_dir(tmp_path, {"features": ["rsi"]})
    assert main([str(model_dir)]) == 1
    captured = capsys.readouterr()
    assert "provenance contract failed" in captured.err
    assert "missing validation results" in captured.err


def test_cli_defaults_to_the_bundled_path(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    assert main([]) == 1
    assert "Model directory is missing" in capsys.readouterr().err


def test_release_without_a_model_falls_back_to_rules_only(
    logger: logging.Logger, tmp_path: Path, monkeypatch
) -> None:
    """The documented consequence of no longer bundling a model in a release."""
    monkeypatch.delenv("TRADING_MODEL_RELEASE_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)

    assert load_tabular_predictor(logger, _Config()) is None
    assert _records(logger) == [
        (
            "WARNING|CatBoost model could not be loaded: CatBoost model not found: "
            "model/catboost_trading_model/catboost_model.cbm."
        )
    ]
