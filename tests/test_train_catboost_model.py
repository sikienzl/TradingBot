import json

import numpy as np
import pandas as pd
import pytest

from src.train_catboost_model import (
    _json_fold,
    add_features,
    align_class_probabilities,
    create_profit_labels,
    generate_walk_forward_splits,
    load_data,
    probability_metrics,
    run_walk_forward_evaluation,
    train_val_split_time,
    validate_training_data,
)


def test_generate_walk_forward_splits_monotonic_windows():
    splits = generate_walk_forward_splits(
        n_rows=1200,
        n_splits=3,
        min_train_size=300,
        min_val_size=100,
    )

    assert len(splits) == 3
    prev_val_end = 0
    for train_start, train_end, val_start, val_end in splits:
        assert train_start == 0
        assert train_end >= 300
        assert val_end > val_start
        assert val_start == train_end
        assert val_start >= prev_val_end
        prev_val_end = val_end


def test_create_profit_labels_applies_roundtrip_costs():
    df = pd.DataFrame(
        {
            "coin": ["BTC", "BTC"],
            "close": [100.0, 100.5],
        }
    )

    out = create_profit_labels(
        df,
        horizon=1,
        buy_threshold=0.002,
        sell_threshold=-0.002,
        fee_per_trade=0.002,
        slippage=0.001,
    )

    # Bruttorendite der ersten Zeile: +0.5%
    gross_return = (100.5 / 100.0) - 1.0
    # Roundtrip-Kosten: 2 * (fee + slippage) = 0.6%
    expected_net = gross_return - 0.006

    assert np.isclose(out.loc[0, "future_net_return"], expected_net)
    assert out.loc[0, "label"] == "halten"


def test_profit_labels_do_not_cross_a_timestamp_gap():
    df = pd.DataFrame(
        {
            "coin": ["ADA/EUR"] * 4,
            "timestamp": pd.to_datetime(
                [
                    "2024-01-01T00:00:00Z",
                    "2024-01-01T01:00:00Z",
                    "2024-01-03T00:00:00Z",
                    "2024-01-03T01:00:00Z",
                ],
                utc=True,
            ),
            "close": [100.0, 110.0, 1000.0, 1100.0],
        }
    )

    out = create_profit_labels(
        df,
        horizon=1,
        buy_threshold=0.05,
        sell_threshold=-0.05,
        fee_per_trade=0.0,
        slippage=0.0,
    )

    assert out.loc[0, "future_net_return"] == pytest.approx(0.1)
    assert pd.isna(out.loc[1, "future_net_return"])
    assert out.loc[2, "future_net_return"] == pytest.approx(0.1)


def test_return_features_restart_after_a_timestamp_gap():
    df = pd.DataFrame(
        {
            "coin": ["ADA/EUR"] * 5,
            "timestamp": pd.to_datetime(
                [
                    "2024-01-01T00:00:00Z",
                    "2024-01-01T01:00:00Z",
                    "2024-01-01T02:00:00Z",
                    "2024-01-03T00:00:00Z",
                    "2024-01-03T01:00:00Z",
                ],
                utc=True,
            ),
            "close": [100.0, 110.0, 121.0, 1000.0, 1100.0],
        }
    )

    out = add_features(df)

    assert pd.isna(out.loc[3, "ret_1"])
    assert out.loc[4, "ret_1"] == pytest.approx(0.1)


def test_train_val_split_purges_labels_that_cross_validation_boundary():
    df = pd.DataFrame(
        {
            "coin": ["BTC"] * 12,
            "timestamp": pd.date_range("2024-01-01", periods=12, freq="1h"),
            "label": [0] * 12,
        }
    )

    train, validation = train_val_split_time(df, train_ratio=0.5, horizon=2)

    assert len(validation) == 6
    assert train["timestamp"].max() == pd.Timestamp("2024-01-01 03:00:00")


def test_json_fold_writes_json_safe_scalars():
    """A fold must survive the trip into model metadata and the release manifest."""
    fold = {
        "fold": np.int64(2),
        "train_size": np.int64(650),
        "early_stop_size": np.int64(70),
        "val_size": np.int64(150),
        "accuracy": np.float64(0.79),
        "macro_f1": np.float32(0.7),
        "weighted_f1": 0.73,
    }

    record = _json_fold(fold)

    assert set(record) == set(fold)
    assert isinstance(record["fold"], int)
    assert isinstance(record["train_size"], int)
    assert isinstance(record["early_stop_size"], int)
    assert isinstance(record["val_size"], int)
    assert all(isinstance(record[key], float) for key in ("accuracy", "macro_f1", "weighted_f1"))
    restored = json.loads(json.dumps(record))
    assert restored["fold"] == 2
    assert restored["train_size"] == 650
    assert restored["early_stop_size"] == 70
    assert restored["accuracy"] == pytest.approx(0.79)
    assert restored["macro_f1"] == pytest.approx(0.7, abs=1e-6)


def test_align_class_probabilities_uses_fixed_label_order():
    raw = np.array([[0.7, 0.3], [0.2, 0.8]])

    aligned = align_class_probabilities(raw, np.array([2, 0]))

    np.testing.assert_allclose(
        aligned,
        np.array([[0.3, 0.0, 0.7], [0.8, 0.0, 0.2]]),
    )


def test_probability_metrics_are_zero_for_perfect_probabilities():
    labels = np.array([0, 1, 2])
    probabilities = np.eye(3)

    metrics = probability_metrics(labels, probabilities)

    assert metrics["multiclass_brier"] == pytest.approx(0.0)
    assert metrics["log_loss"] == pytest.approx(0.0)
    assert metrics["top_label_ece"] == pytest.approx(0.0)
    assert metrics["buy_brier"] == pytest.approx(0.0)
    assert metrics["buy_ece"] == pytest.approx(0.0)
    assert metrics["sell_brier"] == pytest.approx(0.0)
    assert metrics["sell_ece"] == pytest.approx(0.0)


def test_probability_metrics_expose_overconfident_buy_predictions():
    labels = np.array([0, 0, 2, 2])
    probabilities = np.tile(np.array([[0.1, 0.1, 0.8]]), (4, 1))

    metrics = probability_metrics(labels, probabilities)

    assert metrics["buy_brier"] == pytest.approx(0.34)
    assert metrics["buy_ece"] == pytest.approx(0.3)
    assert metrics["top_label_ece"] == pytest.approx(0.3)
    assert metrics["log_loss"] > 0


def test_walk_forward_uses_inner_early_stop_and_outer_test_fold(monkeypatch):
    class FakeClassifier:
        classes_ = np.array([0, 1, 2])

        def __init__(self, **_kwargs):
            self.early_stop_end = None
            self.early_stop_size = 0

        def fit(self, x_train, _y_train, *, eval_set, use_best_model):
            x_early, _y_early = eval_set
            assert use_best_model is True
            assert x_train.index.max() < x_early.index.min()
            self.early_stop_end = x_early.index.max()
            self.early_stop_size = len(x_early)

        def predict_proba(self, x_test):
            assert self.early_stop_end < x_test.index.min()
            assert self.early_stop_size < len(x_test)
            return np.tile(np.array([[0.2, 0.6, 0.2]]), (len(x_test), 1))

    monkeypatch.setattr(
        "src.train_catboost_model.CatBoostClassifier", FakeClassifier
    )
    labels = ["verkaufen", "halten", "kaufen"] * 400
    frame = pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01", periods=len(labels), freq="min"),
            "coin": ["ADA/EUR"] * len(labels),
            "close": np.linspace(1.0, 2.0, len(labels)),
            "rsi": np.full(len(labels), 50.0),
            "label": labels,
        }
    )

    folds = run_walk_forward_evaluation(
        frame,
        n_splits=2,
        min_train_size=300,
        min_val_size=100,
    )

    assert len(folds) == 2
    assert (folds["early_stop_size"] < folds["val_size"]).all()
    assert folds["multiclass_brier"].notna().all()
    assert folds["buy_ece"].notna().all()


def test_load_data_normalizes_utc_timestamps():
    df = pd.DataFrame(
        {
            "coin": ["BTC"] * 3,
            "timestamp": [
                "2024-01-01T00:00:00Z",
                "2024-01-01T01:00:00+00:00",
                "2024-01-01T02:00:00+01:00",
            ],
            "close": [100.0, 101.0, 102.0],
        }
    )

    out = load_data(df)

    assert out["timestamp"].dt.tz is None
    assert out["timestamp"].iloc[0] == pd.Timestamp("2024-01-01 00:00:00")
    assert out["timestamp"].iloc[1] == pd.Timestamp("2024-01-01 01:00:00")
    assert out["timestamp"].iloc[2] == pd.Timestamp("2024-01-01 01:00:00")


def test_load_data_normalizes_naive_timestamps_to_utc(tmp_path):
    data_path = tmp_path / "training.csv"
    data_path.write_text(
        "timestamp,coin,close\n"
        "2026-12-13 12:00:00,BTC/EUR,100.0\n",
        encoding="utf-8",
    )

    df = load_data(str(data_path))

    assert np.issubdtype(df["timestamp"].dtype, np.datetime64)
    assert df["timestamp"].dt.tz is None
    assert df.loc[0, "timestamp"] == pd.Timestamp("2026-12-13 12:00:00")


def test_load_data_rejects_invalid_timestamps(tmp_path):
    data_path = tmp_path / "training.csv"
    data_path.write_text(
        "timestamp,coin,close\n"
        "2026-12-13 12:00:00,BTC/EUR,100.0\n"
        "not-a-timestamp,ETH/EUR,200.0\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="1 invalid timestamp"):
        load_data(str(data_path))


@pytest.mark.parametrize(
    ("labels", "probabilities"),
    [
        (np.array([], dtype=int), np.empty((0, 3))),
        (np.array([3]), np.array([[0.2, 0.3, 0.5]])),
        (np.array([0]), np.array([[0.2, 0.3, 0.4]])),
        (np.array([0]), np.array([[np.nan, 0.0, 1.0]])),
    ],
)
def test_probability_metrics_reject_invalid_inputs(labels, probabilities):
    with pytest.raises(ValueError):
        probability_metrics(labels, probabilities)


def test_train_val_split_purges_per_coin_without_timestamps():
    df = pd.DataFrame(
        {
            "coin": ["BTC", "ETH"] * 6,
            "label": [0] * 12,
        }
    )

    train, validation = train_val_split_time(df, train_ratio=0.5, horizon=1)

    assert len(validation) == 6
    assert train["coin"].tolist() == ["BTC", "ETH"] * 2


def test_validate_training_data_rejects_negative_prices():
    df = pd.DataFrame(
        {
            "coin": ["BTC"] * 3,
            "timestamp": pd.date_range("2024-01-01", periods=3, freq="1h"),
            "close": [100.0, -101.0, 102.0],
        }
    )

    with pytest.raises(ValueError, match="close price must be non-negative"):
        validate_training_data(df)


def test_validate_training_data_rejects_duplicate_market_rows():
    df = pd.DataFrame(
        {
            "coin": ["BTC"] * 3,
            "timestamp": [
                "2024-01-01 00:00:00",
                "2024-01-01 00:00:00",
                "2024-01-01 02:00:00",
            ],
            "close": [100.0, 101.0, 102.0],
        }
    )

    with pytest.raises(ValueError, match="duplicate coin/timestamp"):
        validate_training_data(df)


def test_validate_training_data_rejects_invalid_coin_symbols():
    df = pd.DataFrame(
        {
            "coin": ["BTC/USD", "ETH/EUR"] * 3,
            "timestamp": pd.date_range("2024-01-01", periods=6, freq="1h"),
            "close": [100.0, 101.0, 102.0, 103.0, 104.0, 105.0],
        }
    )

    with pytest.raises(ValueError, match="invalid coin symbol"):
        validate_training_data(df)


def test_validate_training_data_rejects_invalid_close_values():
    df = pd.DataFrame(
        {
            "coin": ["BTC/EUR", "ETH/EUR"],
            "timestamp": ["2026-12-13 12:00:00", "2026-12-13 13:00:00"],
            "close": [100.0, "not-a-number"],
        }
    )

    with pytest.raises(ValueError, match="1 invalid close value"):
        validate_training_data(df)


def test_validate_training_data_rejects_non_positive_close():
    df = pd.DataFrame(
        {
            "coin": ["BTC/EUR"],
            "timestamp": ["2026-12-13 12:00:00"],
            "close": [0.0],
        }
    )

    with pytest.raises(ValueError, match="1 non-positive close value"):
        validate_training_data(df)


def test_validate_training_data_rejects_duplicate_coin_timestamp_rows():
    df = pd.DataFrame(
        {
            "coin": ["BTC/EUR", "BTC/EUR"],
            "timestamp": ["2026-12-13 12:00:00", "2026-12-13 12:00:00"],
            "close": [100.0, 101.0],
        }
    )

    with pytest.raises(ValueError, match="duplicate coin/timestamp"):
        validate_training_data(df)


def test_validate_training_data_normalizes_and_accepts_valid_rows():
    df = pd.DataFrame(
        {
            "coin": [" BTC/EUR ", "ETH/EUR"],
            "timestamp": ["2026-12-13T12:00:00Z", "2026-12-13T13:00:00+01:00"],
            "close": [100.0, 200.0],
        }
    )

    out = validate_training_data(df)

    assert out["coin"].tolist() == ["BTC/EUR", "ETH/EUR"]
    assert out["timestamp"].dt.tz is None
