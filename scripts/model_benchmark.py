"""Read-only model bake-off on the production walk-forward folds.

Trains the CatBoost configuration used by ``src/train_catboost_model.py`` side
by side with scikit-learn alternatives on exactly the same purged, expanding
folds and scores every candidate on the same metric set (accuracy, macro and
weighted F1 plus Brier, log loss and ECE). The point is a comparison, not a
replacement: a winner here is a research finding only, because a releasable
model must be a paired CPU/Hailo artifact produced by the training path with
``--feature-contract hailo``, which no alternative model can be.

    python -m scripts.model_benchmark \
        /data/trading-snapshot/combined-2026-12-17/training_data.csv

The script never writes a model, never touches an exchange and never changes a
threshold, feature contract or risk setting.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from catboost import CatBoostClassifier
from sklearn.ensemble import ExtraTreesClassifier, HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, f1_score

from src.research_signal import RESEARCH_FEATURE_COLUMNS
from src.train_catboost_model import (
    BASE_FEATURE_COLUMNS,
    LABEL_HORIZON,
    LABEL_MAP,
    _purge_training_boundary,
    add_features,
    align_class_probabilities,
    compute_class_weights,
    create_profit_labels,
    generate_walk_forward_splits,
    load_data,
    prepare_xy,
    probability_metrics,
    train_val_split_time,
    validate_training_data,
)

EXIT_READ_ERROR = 2

DERIVED_FEATURE_COLUMNS = ["ret_1", "ret_3", "ret_6", "vol_6"]

# The production configuration, copied from run_walk_forward_evaluation so the
# bake-off measures the model that actually ships.
PRODUCTION_CATBOOST: dict[str, Any] = {
    "iterations": 400,
    "learning_rate": 0.03,
    "depth": 6,
    "loss_function": "MultiClass",
    "eval_metric": "TotalF1",
    "random_seed": 42,
    "verbose": False,
}

MEAN_METRICS = (
    "accuracy",
    "macro_f1",
    "weighted_f1",
    "multiclass_brier",
    "log_loss",
    "top_label_ece",
    "buy_brier",
    "buy_ece",
    "sell_brier",
    "sell_ece",
)


@dataclass(frozen=True)
class Candidate:
    """One classifier plus how it consumes the in-sample early-stop split."""

    name: str
    build: Callable[[list[float]], Any]
    uses_early_stop: bool = False


def _catboost(class_weights: list[float]) -> CatBoostClassifier:
    return CatBoostClassifier(class_weights=class_weights, **PRODUCTION_CATBOOST)


def _logistic(_class_weights: list[float]) -> LogisticRegression:
    return LogisticRegression(max_iter=2000, class_weight="balanced", random_state=42)


def _extra_trees(_class_weights: list[float]) -> ExtraTreesClassifier:
    return ExtraTreesClassifier(
        n_estimators=300,
        class_weight="balanced_subsample",
        random_state=42,
        n_jobs=1,
    )


def _hist_gradient_boosting(_class_weights: list[float]) -> HistGradientBoostingClassifier:
    return HistGradientBoostingClassifier(random_state=42)


CANDIDATES: tuple[Candidate, ...] = (
    Candidate("catboost_production", _catboost, uses_early_stop=True),
    Candidate("logistic_regression", _logistic),
    Candidate("extra_trees", _extra_trees),
    Candidate("hist_gradient_boosting", _hist_gradient_boosting),
)


def feature_audit(df: pd.DataFrame) -> dict[str, list[str]]:
    """Which contract features the CSV really provides, before zero-filling.

    ``prepare_xy`` fills a missing feature with ``0.0``, so a snapshot without
    indicator columns silently trains every model on constant zeros. Reporting
    the split is the only way a reader can tell a weak model apart from an
    empty feature set.
    """
    contract = BASE_FEATURE_COLUMNS + DERIVED_FEATURE_COLUMNS + list(RESEARCH_FEATURE_COLUMNS)
    present = [column for column in contract if column in df.columns]
    return {"present": present, "zero_filled": [c for c in contract if c not in present]}


def _score_fold(
    candidate: Candidate,
    x_train: pd.DataFrame,
    y_train: np.ndarray,
    x_early_stop: pd.DataFrame,
    y_early_stop: np.ndarray,
    x_val: pd.DataFrame,
    y_val: np.ndarray,
) -> dict[str, float] | None:
    if len(np.unique(y_train)) < 2:
        return None
    model = candidate.build(compute_class_weights(y_train))
    if candidate.uses_early_stop:
        model.fit(
            x_train,
            y_train,
            eval_set=(x_early_stop, y_early_stop),
            use_best_model=True,
        )
    else:
        model.fit(x_train, y_train)

    proba = align_class_probabilities(model.predict_proba(x_val), model.classes_)
    predicted = np.argmax(proba, axis=1).astype(int)
    return {
        "accuracy": float(accuracy_score(y_val, predicted)),
        "macro_f1": float(f1_score(y_val, predicted, average="macro", zero_division=0)),
        "weighted_f1": float(f1_score(y_val, predicted, average="weighted", zero_division=0)),
        **probability_metrics(y_val, proba),
    }


def _fold_sizes(
    fit_df: pd.DataFrame, early_stop_df: pd.DataFrame, val_df: pd.DataFrame
) -> dict[str, int]:
    return {
        "train_size": len(fit_df),
        "early_stop_size": len(early_stop_df),
        "val_size": len(val_df),
    }


def _label_support(val_df: pd.DataFrame) -> dict[str, int]:
    counts = val_df["label"].value_counts()
    return {str(label): int(counts.get(label, 0)) for label in LABEL_MAP}


def benchmark_fold(
    df: pd.DataFrame,
    fold_index: int,
    train_end: int,
    val_start: int,
    val_end: int,
    candidates: tuple[Candidate, ...],
    feature_columns: list[str] | None,
) -> list[dict[str, Any]]:
    """One purged expanding fold, scored once per candidate."""
    train_df = _purge_training_boundary(df.iloc[:train_end].copy(), df.iloc[val_start:val_end])
    fit_df, early_stop_df = train_val_split_time(train_df, train_ratio=0.85, horizon=LABEL_HORIZON)
    val_df = df.iloc[val_start:val_end].copy()
    if fit_df.empty or early_stop_df.empty:
        return []

    x_train, y_train, used = prepare_xy(fit_df, feature_columns)
    x_early_stop, y_early_stop, _ = prepare_xy(early_stop_df, feature_columns)
    x_val, y_val, _ = prepare_xy(val_df, feature_columns)

    rows: list[dict[str, Any]] = []
    for candidate in candidates:
        scored = _score_fold(
            candidate, x_train, y_train, x_early_stop, y_early_stop, x_val, y_val
        )
        if scored is None:
            continue
        rows.append(
            {
                "candidate": candidate.name,
                "fold": fold_index,
                "features": len(used),
                **_fold_sizes(fit_df, early_stop_df, val_df),
                **_label_support(val_df),
                **scored,
            }
        )
    return rows


def run_benchmark(
    df: pd.DataFrame,
    *,
    n_splits: int,
    min_train_size: int,
    min_val_size: int,
    feature_columns: list[str] | None,
    candidates: tuple[Candidate, ...] = CANDIDATES,
) -> list[dict[str, Any]]:
    """Identical purged walk-forward folds for every candidate."""
    splits = generate_walk_forward_splits(
        n_rows=len(df),
        n_splits=n_splits,
        min_train_size=min_train_size,
        min_val_size=min_val_size,
    )
    rows: list[dict[str, Any]] = []
    for fold_index, (_train_start, train_end, val_start, val_end) in enumerate(splits, start=1):
        rows.extend(
            benchmark_fold(
                df, fold_index, train_end, val_start, val_end, candidates, feature_columns
            )
        )
    return rows


def prepare_frame(data_path: Path) -> pd.DataFrame:
    """Load, validate, engineer and label exactly like the training path does."""
    df = validate_training_data(load_data(str(data_path)))
    df = add_features(df)
    df = create_profit_labels(df)
    df = df.dropna(subset=["close", "future_net_return", "label"])
    if "timestamp" in df.columns:
        df = df.sort_values(["timestamp"]).reset_index(drop=True)
    return df


def label_mix(df: pd.DataFrame) -> dict[str, Any]:
    """Label counts and the majority-class share an accuracy number is compared to."""
    counts = df["label"].value_counts()
    total = int(counts.sum())
    shares = {str(label): int(counts.get(label, 0)) for label in LABEL_MAP}
    return {
        "counts": shares,
        "total": total,
        "majority_label": max(shares, key=lambda label: shares[label]) if total else None,
        "majority_share": (max(shares.values()) / total) if total else 0.0,
    }


def summarise(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mean metrics per candidate over the folds that candidate scored on."""
    frame = pd.DataFrame(rows)
    summary: list[dict[str, Any]] = []
    for candidate in CANDIDATES:
        subset = frame[frame["candidate"] == candidate.name]
        if subset.empty:
            continue
        summary.append(
            {
                "candidate": candidate.name,
                "folds": len(subset),
                **{metric: float(subset[metric].mean()) for metric in MEAN_METRICS},
            }
        )
    return summary


def build_report(
    df: pd.DataFrame,
    *,
    n_splits: int,
    min_train_size: int,
    min_val_size: int,
    feature_columns: list[str] | None,
) -> dict[str, Any]:
    rows = run_benchmark(
        df,
        n_splits=n_splits,
        min_train_size=min_train_size,
        min_val_size=min_val_size,
        feature_columns=feature_columns,
    )
    return {
        "read_only": True,
        "rows": len(df),
        "label_horizon": LABEL_HORIZON,
        "labels": label_mix(df),
        "feature_contract": feature_audit(df),
        "folds": rows,
        "summary": summarise(rows),
        "notes": [
            (
                "All candidates share the same purged expanding folds; only the "
                "classifier differs. No candidate here can be promoted: a release "
                "requires a paired CPU/Hailo artifact from the hailo feature "
                "contract, which only the CatBoost training path produces."
            ),
            (
                "Judge a candidate on macro-F1, BUY support and calibration "
                "(Brier/ECE), never on accuracy alone - the label mix is imbalanced."
            ),
            (
                "zero_filled features are constant zeros for every model, so a "
                "snapshot without indicator columns measures the feature set, not "
                "the learner."
            ),
        ],
    }


def format_report(report: dict[str, Any]) -> str:
    contract = report["feature_contract"]
    labels = report["labels"]
    label_counts = ", ".join(f"{name}={count}" for name, count in labels["counts"].items())
    majority = (
        f"{labels['majority_label']} ({labels['majority_share']:.1%})"
        if labels["majority_label"] is not None
        else "none"
    )
    lines = [
        f"rows                 : {report['rows']}",
        f"label horizon        : {report['label_horizon']}",
        f"labels               : {label_counts}",
        f"majority class       : {majority}",
        f"features present     : {len(contract['present'])}",
        f"features zero-filled : {len(contract['zero_filled'])}",
    ]
    if contract["zero_filled"]:
        lines.append(f"  zero-filled        : {', '.join(contract['zero_filled'])}")
    lines.append("")
    header = (
        f"{'candidate':<24}{'folds':>6}{'accuracy':>10}{'macro_f1':>10}"
        f"{'w_f1':>8}{'mc_brier':>10}{'log_loss':>10}{'top_ece':>9}{'buy_ece':>9}"
    )
    lines.append(header)
    for row in report["summary"]:
        lines.append(
            f"{row['candidate']:<24}{row['folds']:>6}{row['accuracy']:>10.4f}"
            f"{row['macro_f1']:>10.4f}{row['weighted_f1']:>8.4f}"
            f"{row['multiclass_brier']:>10.4f}{row['log_loss']:>10.4f}"
            f"{row['top_label_ece']:>9.4f}{row['buy_ece']:>9.4f}"
        )
    lines.append("")
    lines.extend(f"note: {note}" for note in report["notes"])
    return "\n".join(lines)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("data_path", type=Path, help="training or snapshot CSV")
    parser.add_argument("--splits", type=int, default=3)
    parser.add_argument("--min-train-size", type=int, default=300)
    parser.add_argument("--min-val-size", type=int, default=100)
    parser.add_argument(
        "--features",
        default="",
        help="comma separated feature subset; defaults to the full training contract",
    )
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    if args.splits < 1 or args.min_train_size < 1 or args.min_val_size < 1:
        print("error: splits and fold sizes must be positive", file=sys.stderr)
        return EXIT_READ_ERROR
    if not args.data_path.is_file():
        print(f"error: data file not found: {args.data_path}", file=sys.stderr)
        return EXIT_READ_ERROR
    try:
        df = prepare_frame(args.data_path)
    except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
        print(f"error: cannot read training data: {exc}", file=sys.stderr)
        return EXIT_READ_ERROR

    columns = [name.strip() for name in args.features.split(",") if name.strip()] or None
    report = build_report(
        df,
        n_splits=args.splits,
        min_train_size=args.min_train_size,
        min_val_size=args.min_val_size,
        feature_columns=columns,
    )
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
