import hashlib
import json
import os
import warnings
from typing import Any

import numpy as np
import pandas as pd
from catboost import CatBoostClassifier
from sklearn.metrics import accuracy_score, classification_report, f1_score

from src.hailo_contract import HAILO_FEATURES, HAILO_LABEL_MAP
from src.research_signal import (
    RESEARCH_FEATURE_COLUMNS,
)

BASE_FEATURE_COLUMNS: list[str] = [
    "rsi",
    "macd",
    "macd_signal",
    "macd_hist",
    "sma_50",
    "sma_200",
    "ema_20",
    "ema_50",
    "ema_200",
    "atr_14",
    "stoch_k",
    "stoch_d",
    "cci_20",
    "obv",
    "bb_upper",
    "bb_middle",
    "bb_lower",
    "volume",
]

LABEL_MAP = {"verkaufen": 0, "halten": 1, "kaufen": 2}
INV_LABEL_MAP = {v: k for k, v in LABEL_MAP.items()}
LABEL_HORIZON = 6


def compute_class_weights(y: np.ndarray, n_classes: int = 3) -> list[float]:
    """Computes inverse-frequency class weights with mean normalized to 1.0."""
    counts = np.bincount(y.astype(int), minlength=n_classes).astype(float)
    total = float(np.sum(counts))
    if total <= 0:
        return [1.0] * n_classes

    weights: list[float] = []
    for c in counts:
        if c <= 0:
            weights.append(1.0)
        else:
            weights.append(total / (n_classes * c))

    mean_weight = float(np.mean(weights)) if weights else 1.0
    if mean_weight <= 0:
        return [1.0] * n_classes
    return [float(w / mean_weight) for w in weights]


def tune_confidence_threshold(
    y_true: np.ndarray,
    proba: np.ndarray,
    hold_label: int = LABEL_MAP["halten"],
    threshold_min: float = 0.40,
    threshold_max: float = 0.80,
    threshold_step: float = 0.01,
) -> tuple[float, dict]:
    """Finds the best confidence threshold by maximizing macro-F1 after abstaining to HOLD."""
    if len(y_true) == 0 or proba.size == 0:
        return 0.45, {"macro_f1": 0.0, "coverage": 0.0}

    conf = np.max(proba, axis=1)
    pred = np.argmax(proba, axis=1).astype(int)

    best_th = 0.45
    best_macro = -1.0
    best_cov = 0.0

    thresholds = np.arange(
        threshold_min,
        threshold_max + threshold_step * 0.5,
        threshold_step,
    )
    for th in thresholds:
        adjusted = pred.copy()
        adjusted[conf < th] = hold_label
        macro = float(f1_score(y_true, adjusted,
                      average="macro", zero_division=0))
        coverage = float(np.mean(conf >= th))

        if macro > best_macro or (np.isclose(macro, best_macro) and coverage > best_cov):
            best_macro = macro
            best_cov = coverage
            best_th = float(th)

    return best_th, {"macro_f1": best_macro, "coverage": best_cov}


def align_class_probabilities(
    probabilities: np.ndarray,
    model_classes: np.ndarray,
    n_classes: int = len(LABEL_MAP),
) -> np.ndarray:
    """Place model probability columns into the fixed integer label order."""
    raw = np.asarray(probabilities, dtype=float)
    classes = np.asarray(model_classes)
    if raw.ndim != 2 or raw.shape[1] != len(classes):
        raise ValueError("probability columns do not match model classes")
    aligned = np.zeros((raw.shape[0], n_classes), dtype=float)
    seen: set[int] = set()
    for column, raw_class in enumerate(classes):
        class_id = int(raw_class)
        if class_id < 0 or class_id >= n_classes or class_id in seen:
            raise ValueError(f"invalid or duplicate model class: {raw_class!r}")
        seen.add(class_id)
        aligned[:, class_id] = raw[:, column]
    return aligned


def _calibration_error(probabilities: np.ndarray, outcomes: np.ndarray, bins: int) -> float:
    bin_ids = np.minimum((probabilities * bins).astype(int), bins - 1)
    error = 0.0
    for bin_id in range(bins):
        selected = bin_ids == bin_id
        if np.any(selected):
            error += float(np.mean(selected)) * abs(
                float(np.mean(probabilities[selected]))
                - float(np.mean(outcomes[selected]))
            )
    return error


def probability_metrics(
    y_true: np.ndarray,
    probabilities: np.ndarray,
    bins: int = 10,
) -> dict[str, float]:
    """Score raw class probabilities on an untouched chronological fold.

    ECE is reported for the top-label confidence and separately for buy/sell
    probabilities. These are diagnostics, not calibrated outputs or thresholds.
    """
    labels = np.asarray(y_true, dtype=int)
    proba = np.asarray(probabilities, dtype=float)
    if bins <= 0:
        raise ValueError("bins must be positive")
    if labels.ndim != 1 or len(labels) == 0:
        raise ValueError("y_true must be a non-empty one-dimensional array")
    if proba.shape != (len(labels), len(LABEL_MAP)):
        raise ValueError("probabilities must have one column per model label")
    if np.any(labels < 0) or np.any(labels >= len(LABEL_MAP)):
        raise ValueError("y_true contains a label outside the model label map")
    if (
        not np.all(np.isfinite(proba))
        or np.any(proba < 0.0)
        or np.any(proba > 1.0)
        or not np.allclose(proba.sum(axis=1), 1.0, atol=1e-6)
    ):
        raise ValueError("probabilities must be finite, in [0, 1], and sum to 1")

    one_hot = np.eye(len(LABEL_MAP), dtype=float)[labels]
    multiclass_brier = float(np.mean(np.sum((proba - one_hot) ** 2, axis=1)))
    chosen_probability = proba[np.arange(len(labels)), labels]
    log_loss = float(-np.mean(np.log(np.clip(chosen_probability, 1e-15, 1.0))))

    top_class = np.argmax(proba, axis=1)
    top_confidence = np.max(proba, axis=1)
    top_correct = (top_class == labels).astype(float)
    buy_class = LABEL_MAP["kaufen"]
    sell_class = LABEL_MAP["verkaufen"]
    buy_outcome = (labels == buy_class).astype(float)
    sell_outcome = (labels == sell_class).astype(float)
    return {
        "multiclass_brier": multiclass_brier,
        "log_loss": log_loss,
        "top_label_ece": _calibration_error(top_confidence, top_correct, bins),
        "buy_brier": float(np.mean((proba[:, buy_class] - buy_outcome) ** 2)),
        "buy_ece": _calibration_error(proba[:, buy_class], buy_outcome, bins),
        "sell_brier": float(np.mean((proba[:, sell_class] - sell_outcome) ** 2)),
        "sell_ece": _calibration_error(proba[:, sell_class], sell_outcome, bins),
    }


def load_data(path: str | pd.DataFrame = "training_data.csv") -> pd.DataFrame:
    df = pd.read_csv(path) if isinstance(path, (str, os.PathLike)) else path.copy()
    if "timestamp" in df.columns:
        timestamps = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
        if timestamps.isna().any():
            invalid_count = int(timestamps.isna().sum())
            raise ValueError(
                f"Training data contains {invalid_count} invalid timestamp value(s)"
            )
        df["timestamp"] = timestamps.dt.tz_convert("UTC").dt.tz_localize(None)
    return df


def _time_series_groupers(df: pd.DataFrame) -> list[pd.Series]:
    """Group rows by asset and contiguous timestamp segment, when timestamps exist."""
    groupers = [df["coin"]] if "coin" in df.columns else []
    if "timestamp" not in df.columns or df.empty:
        return groupers

    timestamps = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
    if timestamps.isna().any():
        raise ValueError("Training data contains invalid timestamps")
    assets = (
        df["coin"].astype(str)
        if "coin" in df.columns
        else pd.Series("__all__", index=df.index)
    )
    intervals = timestamps.groupby(assets, sort=False).diff()
    positive_intervals = intervals[intervals > pd.Timedelta(0)]
    cadence_by_asset = positive_intervals.groupby(
        assets.loc[positive_intervals.index], sort=False
    ).median()
    typical_interval = assets.map(cadence_by_asset)
    segment_start = (
        intervals.isna()
        | (intervals <= pd.Timedelta(0))
        | (intervals > typical_interval * 1.5)
    )
    segments = segment_start.groupby(assets, sort=False).cumsum()
    return [*groupers, segments]


def add_features(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()

    if "coin" in out.columns and "timestamp" in out.columns:
        out = out.sort_values(["coin", "timestamp"]).reset_index(drop=True)
    elif "timestamp" in out.columns:
        out = out.sort_values(["timestamp"]).reset_index(drop=True)

    # Additional robust features
    if "close" in out.columns:
        groupers = _time_series_groupers(out)
        close = out.groupby(groupers, sort=False)["close"] if groupers else out["close"]
        out["ret_1"] = close.pct_change(1)
        out["ret_3"] = close.pct_change(3)
        out["ret_6"] = close.pct_change(6)
        one_bar_returns = (
            out.groupby(groupers, sort=False)["close"].pct_change()
            if groupers
            else out["close"].pct_change()
        )
        out["vol_6"] = (
            one_bar_returns.groupby(groupers, sort=False).transform(
                lambda values: values.rolling(6).std()
            )
            if groupers
            else one_bar_returns.rolling(6).std()
        )

    return out


def create_profit_labels(
    df: pd.DataFrame,
    horizon: int = 6,
    buy_threshold: float = 0.012,
    sell_threshold: float = -0.012,
    fee_per_trade: float = 0.002,
    slippage: float = 0.001,
) -> pd.DataFrame:
    out = df.copy()

    groupers = _time_series_groupers(out)
    if groupers:
        future_close = out.groupby(groupers, sort=False)["close"].shift(-horizon)
    else:
        future_close = out["close"].shift(-horizon)

    gross_return = (future_close / out["close"]) - 1.0

    # Roundtrip-Kosten: Entry+Exit
    total_cost = 2.0 * (fee_per_trade + slippage)
    net_return = gross_return - total_cost
    out["future_net_return"] = net_return

    out["label"] = np.where(
        out["future_net_return"] >= buy_threshold,
        "kaufen",
        np.where(out["future_net_return"] <=
                 sell_threshold, "verkaufen", "halten"),
    )

    return out


def _purge_training_boundary(
    train_df: pd.DataFrame,
    val_df: pd.DataFrame,
    horizon: int = LABEL_HORIZON,
) -> pd.DataFrame:
    """Drops training rows whose forward label window overlaps validation."""
    if train_df.empty or val_df.empty or horizon <= 0:
        return train_df.copy()

    combined = pd.concat([train_df, val_df], ignore_index=True)
    positions = pd.Series(np.arange(len(combined)), index=combined.index)
    if "coin" in combined.columns:
        grouped_positions = positions.groupby(combined["coin"], sort=False)
        future_positions = grouped_positions.shift(-horizon)
    else:
        future_positions = positions.shift(-horizon)

    if "timestamp" in combined.columns and "timestamp" in val_df.columns:
        future_timestamps = (
            combined.groupby("coin", sort=False)["timestamp"].shift(-horizon)
            if "coin" in combined.columns
            else combined["timestamp"].shift(-horizon)
        )
        validation_start = val_df["timestamp"].min()
        keep = future_timestamps.iloc[:len(train_df)] < validation_start
    else:
        keep = future_positions.iloc[:len(train_df)] < len(train_df)

    return train_df.iloc[np.flatnonzero(keep.fillna(False).to_numpy())].copy()


def train_val_split_time(
    df: pd.DataFrame,
    train_ratio: float = 0.8,
    horizon: int = LABEL_HORIZON,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    split_idx = int(len(df) * train_ratio)
    train_df = df.iloc[:split_idx].copy()
    val_df = df.iloc[split_idx:].copy()
    return _purge_training_boundary(train_df, val_df, horizon), val_df


def generate_walk_forward_splits(
    n_rows: int,
    n_splits: int = 3,
    min_train_size: int = 300,
    min_val_size: int = 100,
) -> list[tuple[int, int, int, int]]:
    """Erzeugt expanding-window Splits: Train [0:train_end), Val [val_start:val_end)."""
    if n_rows <= 0 or n_splits <= 0:
        return []

    max_splits_by_val = max(1, n_rows // max(min_val_size, 1))
    effective_splits = min(n_splits, max_splits_by_val)
    val_size = max(min_val_size, n_rows // (effective_splits + 1))

    splits: list[tuple[int, int, int, int]] = []
    train_end = max(min_train_size, val_size)
    for _ in range(effective_splits):
        val_start = train_end
        val_end = min(val_start + val_size, n_rows)
        if val_start >= n_rows or val_end - val_start < min_val_size:
            break
        if train_end < min_train_size:
            break
        splits.append((0, train_end, val_start, val_end))
        train_end = val_end

    return splits


def run_walk_forward_evaluation(
    df: pd.DataFrame,
    n_splits: int = 3,
    min_train_size: int = 300,
    min_val_size: int = 100,
) -> pd.DataFrame:
    """Runs walk-forward evaluation and returns metrics per fold."""
    splits = generate_walk_forward_splits(
        n_rows=len(df),
        n_splits=n_splits,
        min_train_size=min_train_size,
        min_val_size=min_val_size,
    )
    if not splits:
        return pd.DataFrame()

    rows = []
    for fold_idx, (train_start, train_end, val_start, val_end) in enumerate(splits, start=1):
        train_df = df.iloc[train_start:train_end].copy()
        val_df = df.iloc[val_start:val_end].copy()
        train_df = _purge_training_boundary(train_df, val_df)
        if train_df.empty:
            continue

        fit_df, early_stop_df = train_val_split_time(
            train_df,
            train_ratio=0.85,
            horizon=LABEL_HORIZON,
        )
        if fit_df.empty or early_stop_df.empty:
            continue

        x_train, y_train, _ = prepare_xy(fit_df)
        x_early_stop, y_early_stop, _ = prepare_xy(early_stop_df)
        x_val, y_val, _ = prepare_xy(val_df)
        class_weights = compute_class_weights(y_train)

        model = CatBoostClassifier(
            iterations=400,
            learning_rate=0.03,
            depth=6,
            loss_function="MultiClass",
            eval_metric="TotalF1",
            class_weights=class_weights,
            random_seed=42,
            verbose=False,
        )
        model.fit(
            x_train,
            y_train,
            eval_set=(x_early_stop, y_early_stop),
            use_best_model=True,
        )

        fold_proba = align_class_probabilities(
            model.predict_proba(x_val), model.classes_
        )
        y_pred = np.argmax(fold_proba, axis=1).astype(int)
        probability_report = probability_metrics(y_val, fold_proba)
        rows.append({
            "fold": fold_idx,
            "train_size": len(x_train),
            "early_stop_size": len(x_early_stop),
            "val_size": len(x_val),
            "accuracy": float(accuracy_score(y_val, y_pred)),
            "macro_f1": float(f1_score(y_val, y_pred, average="macro", zero_division=0)),
            "weighted_f1": float(f1_score(y_val, y_pred, average="weighted", zero_division=0)),
            **probability_report,
        })

    return pd.DataFrame(rows)


def _json_fold(fold: dict[str, Any]) -> dict[str, Any]:
    """One walk-forward fold as JSON-safe scalars for the model metadata."""
    record: dict[str, Any] = {}
    for key, value in fold.items():
        if key in ("fold", "train_size", "early_stop_size", "val_size"):
            record[key] = int(value)
        else:
            record[key] = float(value)
    return record


def prepare_xy(
    df: pd.DataFrame,
    feature_columns: list[str] | None = None,
) -> tuple[pd.DataFrame, np.ndarray, list[str]]:
    all_features = BASE_FEATURE_COLUMNS + [
        "ret_1", "ret_3", "ret_6", "vol_6"] + RESEARCH_FEATURE_COLUMNS
    available_features = (
        list(feature_columns) if feature_columns is not None
        else [c for c in all_features if c in df.columns]
    )
    for column in available_features:
        if column not in df.columns:
            df[column] = 0.0
    x = df[available_features].copy()
    y = df["label"].map(LABEL_MAP).values
    x = x.replace([np.inf, -np.inf], np.nan).fillna(0.0)
    return x, y, available_features


def train_model(
    data_path: str = "training_data.csv",
    output_dir: str = "./model/catboost_trading_model",
    walk_forward_splits: int = 3,
    research_signal_path: str = "",
    feature_contract: str = "general",
) -> None:
    if feature_contract not in {"general", "hailo"}:
        raise ValueError("feature_contract must be 'general' or 'hailo'")
    digest = hashlib.sha256()
    with open(data_path, "rb") as training_file:
        for block in iter(lambda: training_file.read(1 << 20), b""):
            digest.update(block)
    training_data_sha256 = digest.hexdigest()
    df = load_data(data_path)
    df = validate_training_data(df)
    df = add_features(df)
    present_research_features = set(RESEARCH_FEATURE_COLUMNS).intersection(
        df.columns
    )
    if present_research_features and len(present_research_features) != len(
        RESEARCH_FEATURE_COLUMNS
    ):
        warnings.warn(
            "Incomplete historical research features found; excluding them "
            "from training.",
            UserWarning,
            stacklevel=2,
        )
        df = df.drop(columns=list(present_research_features))
    elif research_signal_path or os.getenv("RESEARCH_SIGNAL_PATH"):
        warnings.warn(
            "The latest research signal file is not applied to historical "
            "training rows. Provide timestamp-aligned research feature columns "
            "in the training data to train with research signals.",
            UserWarning,
            stacklevel=2,
        )
    df = create_profit_labels(df)

    required = ["close", "label"]
    missing = [c for c in required if c not in df.columns]
    if missing:
        raise ValueError(f"Fehlende Spalten: {missing}")

    df = df.dropna(subset=["close", "future_net_return", "label"])

    if "timestamp" in df.columns:
        df = df.sort_values(["timestamp"]).reset_index(drop=True)

    train_df, val_df = train_val_split_time(
        df, train_ratio=0.8, horizon=LABEL_HORIZON
    )
    feature_columns = list(HAILO_FEATURES) if feature_contract == "hailo" else None
    x_train, y_train, features = prepare_xy(train_df, feature_columns)
    x_val, y_val, _ = prepare_xy(val_df, feature_columns)
    class_weights = compute_class_weights(y_train)

    model = CatBoostClassifier(
        iterations=600,
        learning_rate=0.03,
        depth=6,
        loss_function="MultiClass",
        eval_metric="TotalF1",
        class_weights=class_weights,
        random_seed=42,
        verbose=100,
    )

    model.fit(x_train, y_train, eval_set=(x_val, y_val), use_best_model=True)

    os.makedirs(output_dir, exist_ok=True)
    model_path = os.path.join(output_dir, "catboost_model.cbm")
    meta_path = os.path.join(output_dir, "metadata.json")

    model.save_model(model_path)

    val_proba = align_class_probabilities(model.predict_proba(x_val), model.classes_)
    recommended_conf_threshold, threshold_stats = tune_confidence_threshold(
        y_true=y_val,
        proba=val_proba,
        hold_label=LABEL_MAP["halten"],
        threshold_min=0.40,
        threshold_max=0.80,
        threshold_step=0.01,
    )

    y_pred = model.predict(x_val).reshape(-1).astype(int)
    validation_metrics = {
        "rows": len(y_val),
        "accuracy": float(accuracy_score(y_val, y_pred)),
        "macro_f1": float(f1_score(y_val, y_pred, average="macro", zero_division=0)),
        "threshold_macro_f1": float(threshold_stats["macro_f1"]),
        "threshold_coverage": float(threshold_stats["coverage"]),
    }

    # Walk-forward evaluation runs before the metadata is written so the folds
    # become part of the model record: a paired release carries its full
    # validation evidence, and chronological splits are the only forward-looking
    # evidence this training path produces.
    walk_forward_df = run_walk_forward_evaluation(
        df,
        n_splits=walk_forward_splits,
        min_train_size=300,
        min_val_size=100,
    )
    walk_forward_folds: list[dict[str, Any]] = []
    walk_forward_summary: dict[str, float] = {}
    if not walk_forward_df.empty:
        walk_forward_folds = [_json_fold(fold) for fold in walk_forward_df.to_dict("records")]
        walk_forward_summary = {
            "folds": float(len(walk_forward_folds)),
            "accuracy": float(walk_forward_df["accuracy"].mean()),
            "macro_f1": float(walk_forward_df["macro_f1"].mean()),
            "weighted_f1": float(walk_forward_df["weighted_f1"].mean()),
            **{
                metric: float(walk_forward_df[metric].mean())
                for metric in (
                    "multiclass_brier",
                    "log_loss",
                    "top_label_ece",
                    "buy_brier",
                    "buy_ece",
                    "sell_brier",
                    "sell_ece",
                )
            },
        }

    metadata = {
        "features": features,
        "label_map": HAILO_LABEL_MAP if feature_contract == "hailo" else LABEL_MAP,
        "feature_contract": feature_contract,
        "training_data_sha256": training_data_sha256,
        "label_horizon": LABEL_HORIZON,
        "train_rows": len(y_train),
        "validation_rows": len(y_val),
        "validation": validation_metrics,
        "walk_forward": walk_forward_folds,
        "walk_forward_summary": walk_forward_summary,
        "class_weights": class_weights,
        "recommended_confidence_threshold": recommended_conf_threshold,
        "recommended_confidence_threshold_stats": threshold_stats,
        "margin_threshold": 0.03,
    }
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(metadata, f, ensure_ascii=True, indent=2)

    y_pred_labels = [INV_LABEL_MAP[v] for v in y_pred]
    y_true_labels = [INV_LABEL_MAP[v] for v in y_val]

    print("\n=== Validierungsreport (CatBoost) ===")
    print(classification_report(y_true_labels, y_pred_labels, digits=3))
    print(
        "Empfohlene Confidence-Schwelle: "
        f"{recommended_conf_threshold:.2f} "
        f"(macro_f1={threshold_stats['macro_f1']:.4f}, coverage={threshold_stats['coverage']:.2%})"
    )

    if walk_forward_df.empty:
        print("\n=== Walk-Forward Evaluation ===")
        print("Insufficient data for walk-forward splits.")
    else:
        print("\n=== Walk-Forward Evaluation ===")
        print(walk_forward_df.to_string(
            index=False, float_format=lambda v: f"{v:.4f}"))
        print(
            "Mittelwerte: "
            f"accuracy={walk_forward_df['accuracy'].mean():.4f}, "
            f"macro_f1={walk_forward_df['macro_f1'].mean():.4f}, "
            f"weighted_f1={walk_forward_df['weighted_f1'].mean():.4f}, "
            f"brier={walk_forward_df['multiclass_brier'].mean():.4f}, "
            f"log_loss={walk_forward_df['log_loss'].mean():.4f}, "
            f"buy_ece={walk_forward_df['buy_ece'].mean():.4f}, "
            f"sell_ece={walk_forward_df['sell_ece'].mean():.4f}"
        )
        walk_forward_path = os.path.join(output_dir, "walk_forward_report.csv")
        walk_forward_df.to_csv(walk_forward_path, index=False)
        print(f"Walk-Forward Report gespeichert: {walk_forward_path}")

    print(f"\nModell gespeichert: {model_path}")


def _validate_training_timestamps(df: pd.DataFrame) -> pd.DataFrame:
    if "timestamp" not in df.columns:
        return df
    timestamps = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
    if timestamps.isna().any():
        invalid_count = int(timestamps.isna().sum())
        raise ValueError(
            f"Training data contains {invalid_count} invalid timestamp value(s)"
        )
    out = df.copy()
    out["timestamp"] = timestamps.dt.tz_convert("UTC").dt.tz_localize(None)
    return out


def _validate_training_coins(df: pd.DataFrame) -> pd.DataFrame:
    if "coin" not in df.columns:
        return df
    coins = df["coin"].astype("string").str.strip()
    if coins.isna().any() or coins.eq("").any():
        raise ValueError("Training data contains empty coin symbols")
    invalid_coins = coins.map(
        lambda coin: bool("/" in coin and not coin.endswith("/EUR"))
    )
    if invalid_coins.any():
        raise ValueError("Training data contains invalid coin symbol(s)")
    out = df.copy()
    out["coin"] = coins
    return out


def _validate_training_close(df: pd.DataFrame) -> pd.DataFrame:
    if "close" not in df.columns:
        return df
    close = pd.to_numeric(df["close"], errors="coerce")
    if close.isna().any():
        invalid_count = int(close.isna().sum())
        raise ValueError(
            f"Training data contains {invalid_count} invalid close value(s)"
        )
    if not np.isfinite(close.to_numpy()).all():
        raise ValueError("Training data contains non-finite close values")
    negative_count = int((close < 0).sum())
    if negative_count:
        raise ValueError(
            f"close price must be non-negative; found {negative_count} value(s)"
        )
    zero_count = int((close == 0).sum())
    if zero_count:
        raise ValueError(
            f"Training data contains {zero_count} non-positive close value(s)"
        )
    out = df.copy()
    out["close"] = close
    return out


def validate_training_data(df: pd.DataFrame) -> pd.DataFrame:
    """Validate market rows before feature engineering or label generation."""
    if df.empty:
        raise ValueError("Training data is empty")
    out = _validate_training_timestamps(df)
    out = _validate_training_coins(out)
    out = _validate_training_close(out)
    if "coin" in out.columns and "timestamp" in out.columns:
        duplicate_count = int(out.duplicated(["coin", "timestamp"], keep=False).sum())
        if duplicate_count:
            raise ValueError(
                f"Training data contains {duplicate_count} duplicate coin/timestamp row(s)"
            )
    return out


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="Train CatBoost trading model with optional AutoResearch features."
    )
    parser.add_argument("--data-path", default="training_data.csv")
    parser.add_argument(
        "--output-dir", default="./model/catboost_trading_model")
    parser.add_argument(
        "--feature-contract", choices=("general", "hailo"), default="general",
        help="Use the fixed Hailo feature/label contract for a paired CPU/Hailo release.",
    )
    parser.add_argument("--walk-forward-splits", type=int, default=3)
    parser.add_argument(
        "--research-signal-path",
        default="",
        help=(
            "Inference-only latest AutoResearch JSON path; it is not applied "
            "to historical training rows. Can also be set via RESEARCH_SIGNAL_PATH."
        ),
    )
    args = parser.parse_args()

    train_model(
        data_path=args.data_path,
        output_dir=args.output_dir,
        walk_forward_splits=args.walk_forward_splits,
        research_signal_path=args.research_signal_path,
        feature_contract=args.feature_contract,
    )


if __name__ == "__main__":
    main()
