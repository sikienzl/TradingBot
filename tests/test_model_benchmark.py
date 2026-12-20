"""Tests for the read-only model bake-off on the production walk-forward folds."""

import json
import math

import numpy as np
import pandas as pd

from scripts import model_benchmark as bench

HEADER = "timestamp,coin,open,high,low,close,volume\n"


def _oscillating_closes(n, amplitude=0.03, period=24, phase=0.0):
    base = np.sin(2.0 * np.pi * (np.arange(n) + phase) / period) * amplitude
    return [100.0 * (1.0 + value) for value in base]


def _csv(n_per_coin=160, coins=("ETH/EUR", "SOL/EUR")):
    lines = []
    step = pd.Timedelta(hours=1)
    base = pd.Timestamp("2026-01-01T00:00:00+00:00")
    for index, coin in enumerate(coins):
        closes = _oscillating_closes(n_per_coin, phase=index * 3)
        for row, close in enumerate(closes):
            high = close * 1.004
            low = close * 0.996
            lines.append(
                f"{(base + row * step).isoformat()},{coin},{close:.6f},{high:.6f},"
                f"{low:.6f},{close:.6f},{1000.0 + row}\n"
            )
    return HEADER + "".join(lines)


def _frame(tmp_path, **kwargs):
    path = tmp_path / "training_data.csv"
    path.write_text(_csv(**kwargs), encoding="utf-8")
    return path


def _prepared(tmp_path, **kwargs):
    return bench.prepare_frame(_frame(tmp_path, **kwargs))


class _StubModel:
    """Records how the harness fits it and returns a fixed probability matrix."""

    def __init__(self):
        self.classes_ = np.array([0, 1, 2])
        self.fit_kwargs = None
        self.predict_calls = 0

    def fit(self, x, y, **kwargs):
        self.fit_kwargs = kwargs
        return self

    def predict_proba(self, x):
        self.predict_calls += 1
        rows = len(x)
        return np.tile(np.array([0.2, 0.5, 0.3]), (rows, 1))


def test_prepare_frame_labels_every_coin_without_crossing_boundaries(tmp_path):
    frame = _prepared(tmp_path)
    assert len(frame) == 2 * 160 - 12
    assert set(frame["label"]) <= {"kaufen", "halten", "verkaufen"}
    assert frame["future_net_return"].notna().all()


def test_feature_audit_names_the_zero_filled_columns(tmp_path):
    audit = bench.feature_audit(_prepared(tmp_path))
    assert "close" not in audit["present"]
    assert "ret_1" in audit["present"] and "vol_6" in audit["present"]
    assert "rsi" in audit["zero_filled"]
    assert "atr_14" in audit["zero_filled"]
    assert set(audit["present"]).isdisjoint(audit["zero_filled"])


def test_feature_audit_reports_indicator_columns_the_csv_provides(tmp_path):
    frame = _prepared(tmp_path)
    for column in ("rsi", "atr_14", "bb_upper"):
        frame[column] = 1.0
    audit = bench.feature_audit(frame)
    assert {"rsi", "atr_14", "bb_upper"}.issubset(audit["present"])


def test_label_mix_reports_the_majority_share_accuracy_is_compared_to(tmp_path):
    mix = bench.label_mix(_prepared(tmp_path))
    assert sum(mix["counts"].values()) == mix["total"]
    assert set(mix["counts"]) == set(bench.LABEL_MAP)
    assert mix["majority_label"] in bench.LABEL_MAP
    assert 0.0 < mix["majority_share"] <= 1.0
    assert mix["majority_share"] == (
        max(mix["counts"].values()) / mix["total"]
    )


def test_label_mix_of_an_empty_frame_has_no_majority():
    empty = pd.DataFrame({"label": []})
    mix = bench.label_mix(empty)
    assert mix["total"] == 0
    assert mix["majority_label"] is None
    assert mix["majority_share"] == 0.0
    assert set(mix["counts"]) == set(bench.LABEL_MAP)


def test_every_candidate_is_scored_on_identical_folds(tmp_path):
    frame = _prepared(tmp_path)
    rows = bench.run_benchmark(
        frame,
        n_splits=2,
        min_train_size=80,
        min_val_size=40,
        feature_columns=None,
    )
    assert len(rows) == len(bench.CANDIDATES) * 2
    by_fold: dict[int, set[int]] = {}
    for row in rows:
        by_fold.setdefault(row["fold"], set()).add(row["val_size"])
    assert all(len(sizes) == 1 for sizes in by_fold.values())
    assert {row["candidate"] for row in rows} == {c.name for c in bench.CANDIDATES}


def test_metrics_are_valid_probabilities_and_scores(tmp_path):
    frame = _prepared(tmp_path)
    rows = bench.run_benchmark(
        frame,
        n_splits=2,
        min_train_size=80,
        min_val_size=40,
        feature_columns=None,
    )
    for row in rows:
        for metric in bench.MEAN_METRICS:
            assert math.isfinite(row[metric]), (row["candidate"], metric)
        assert 0.0 <= row["accuracy"] <= 1.0
        assert row["multiclass_brier"] >= 0.0
        assert row["train_size"] > 0 and row["val_size"] > 0
        assert sum(row[label] for label in ("kaufen", "halten", "verkaufen")) == row["val_size"]


def test_summary_averages_per_candidate_over_its_folds(tmp_path):
    frame = _prepared(tmp_path)
    report = bench.build_report(
        frame,
        n_splits=2,
        min_train_size=80,
        min_val_size=40,
        feature_columns=None,
    )
    assert len(report["summary"]) == len(bench.CANDIDATES)
    for entry in report["summary"]:
        assert entry["folds"] == 2
        assert 0.0 <= entry["accuracy"] <= 1.0
    assert report["read_only"] is True
    assert report["feature_contract"]["zero_filled"]
    assert report["notes"]


def test_explicit_feature_subset_is_used(tmp_path):
    frame = _prepared(tmp_path)
    rows = bench.run_benchmark(
        frame,
        n_splits=2,
        min_train_size=80,
        min_val_size=40,
        feature_columns=["ret_1", "ret_3"],
    )
    assert {row["features"] for row in rows} == {2}


def test_production_catboost_gets_the_in_sample_early_stop_set(tmp_path):
    stub = _StubModel()
    candidate = bench.Candidate("stub", lambda weights: stub, uses_early_stop=True)
    frame = _prepared(tmp_path)
    rows = bench.run_benchmark(
        frame,
        n_splits=1,
        min_train_size=80,
        min_val_size=40,
        feature_columns=["ret_1"],
        candidates=(candidate,),
    )
    assert len(rows) == 1
    assert stub.fit_kwargs is not None
    assert stub.fit_kwargs["use_best_model"] is True
    assert len(stub.fit_kwargs["eval_set"][0]) == rows[0]["early_stop_size"]


def test_candidate_without_early_stop_is_fit_on_training_only(tmp_path):
    stub = _StubModel()
    candidate = bench.Candidate("plain", lambda weights: stub)
    frame = _prepared(tmp_path)
    bench.run_benchmark(
        frame,
        n_splits=1,
        min_train_size=80,
        min_val_size=40,
        feature_columns=["ret_1"],
        candidates=(candidate,),
    )
    assert stub.fit_kwargs == {}


def test_fold_without_two_training_classes_is_skipped(tmp_path):
    frame = _prepared(tmp_path)
    frame["label"] = "halten"
    frame["future_net_return"] = 0.0
    assert (
        bench.run_benchmark(
            frame,
            n_splits=2,
            min_train_size=80,
            min_val_size=40,
            feature_columns=["ret_1"],
        )
        == []
    )


def test_main_prints_json_and_never_writes_the_source(tmp_path, capsys):
    path = _frame(tmp_path)
    before = path.read_bytes()
    code = bench.main([str(path), "--splits", "1", "--min-train-size", "80",
                       "--min-val-size", "40", "--json"])
    assert code == 0
    assert path.read_bytes() == before
    payload = json.loads(capsys.readouterr().out)
    assert payload["read_only"] is True
    assert len(payload["summary"]) == len(bench.CANDIDATES)
    assert payload["folds"]


def test_main_prints_a_readable_table(tmp_path, capsys):
    path = _frame(tmp_path)
    code = bench.main([str(path), "--splits", "1", "--min-train-size", "80",
                       "--min-val-size", "40"])
    assert code == 0
    out = capsys.readouterr().out
    assert "candidate" in out and "macro_f1" in out
    assert "labels               :" in out
    assert "majority class       :" in out
    for candidate in bench.CANDIDATES:
        assert candidate.name in out
    assert "note: Judge a candidate on macro-F1" in out


def test_main_rejects_bad_fold_sizes(tmp_path, capsys):
    path = _frame(tmp_path)
    assert bench.main([str(path), "--splits", "0"]) == bench.EXIT_READ_ERROR
    assert "must be positive" in capsys.readouterr().err


def test_main_reports_missing_file(tmp_path, capsys):
    assert bench.main([str(tmp_path / "gone.csv")]) == bench.EXIT_READ_ERROR
    assert "not found" in capsys.readouterr().err


def test_main_reports_unreadable_data(tmp_path, capsys):
    path = tmp_path / "bad.csv"
    path.write_text(HEADER + "nope,ETH/EUR,1,2,0.5,1,1\n", encoding="utf-8")
    assert bench.main([str(path)]) == bench.EXIT_READ_ERROR
    assert "cannot read training data" in capsys.readouterr().err
