import json

import pandas as pd

from scripts.combine_training_data import combine_training_data, main
from scripts.create_training_snapshot import create_training_snapshot


def _snapshot(tmp_path, name, rows, cutoff):
    source = tmp_path / f"{name}-source.csv"
    output = tmp_path / name
    pd.DataFrame(rows).to_csv(source, index=False)
    create_training_snapshot(source, output, cutoff=cutoff)
    return output


def test_combine_resamples_snapshots_and_preserves_overlap(tmp_path):
    historical = tmp_path / "historical.csv"
    pd.DataFrame([
        {
            "timestamp": "2026-11-13T00:00:00Z",
            "symbol": "ETH/EUR",
            "open": 100.0,
            "high": 110.0,
            "low": 90.0,
            "close": 105.0,
            "volume": 10.0,
        }
    ]).to_csv(historical, index=False)

    first = _snapshot(
        tmp_path,
        "snapshot-1",
        [
            {"timestamp": "2026-11-14T10:00:00Z", "coin": "ETH/EUR", "open": 105.0, "high": 106.0, "low": 104.0, "close": 105.5, "volume": 2.0},
            {"timestamp": "2026-11-14T11:00:00Z", "coin": "ETH/EUR", "open": 105.5, "high": 108.0, "low": 105.0, "close": 107.0, "volume": 3.0},
        ],
        "2026-11-14T11:00:00Z",
    )

    result = combine_training_data(
        historical,
        [first],
        tmp_path / "combined",
        timeframe="1d",
    )

    combined = pd.read_csv(tmp_path / "combined" / "training_data.csv")
    assert len(combined) == 2
    assert result["rows"] == 2
    assert result["status"] == "ok"
    daily = combined[combined["coin"] == "ETH/EUR"]
    november14 = daily[daily["timestamp"].str.startswith("2026-11-14")].iloc[0]
    assert november14["open"] == 105.0
    assert november14["high"] == 108.0
    assert november14["low"] == 104.0
    assert november14["close"] == 107.0
    assert november14["volume"] == 5.0


def test_combine_rejects_conflicting_overlap(tmp_path):
    historical = tmp_path / "historical.csv"
    pd.DataFrame([{
        "timestamp": "2026-11-14T00:00:00Z", "symbol": "ETH/EUR",
        "open": 100.0, "high": 110.0, "low": 90.0, "close": 105.0, "volume": 10.0,
    }]).to_csv(historical, index=False)
    snapshot = _snapshot(
        tmp_path,
        "snapshot-1",
        [{"timestamp": "2026-11-14T10:00:00Z", "coin": "ETH/EUR", "open": 100.0, "high": 120.0, "low": 90.0, "close": 105.0, "volume": 10.0}],
        "2026-11-14T10:00:00Z",
    )

    try:
        combine_training_data(historical, [snapshot], tmp_path / "combined", timeframe="1d")
    except ValueError as exc:
        assert "conflicting source overlap" in str(exc)
    else:
        raise AssertionError("conflicting overlap was accepted")


def test_combine_requires_snapshot(tmp_path):
    historical = tmp_path / "historical.csv"
    pd.DataFrame([{
        "timestamp": "2026-11-14T00:00:00Z", "symbol": "ETH/EUR",
        "open": 100.0, "high": 110.0, "low": 90.0, "close": 105.0, "volume": 10.0,
    }]).to_csv(historical, index=False)

    try:
        combine_training_data(historical, [], tmp_path / "combined")
    except ValueError as exc:
        assert "at least one --snapshot" in str(exc)
    else:
        raise AssertionError("missing snapshot input was accepted")


def test_combine_cli_prints_summary(tmp_path, capsys):
    historical = tmp_path / "historical.csv"
    pd.DataFrame([{
        "timestamp": "2026-11-14T00:00:00Z", "symbol": "ETH/EUR",
        "open": 100.0, "high": 110.0, "low": 90.0, "close": 105.0, "volume": 10.0,
    }]).to_csv(historical, index=False)
    snapshot = _snapshot(
        tmp_path,
        "snapshot-1",
        [{"timestamp": "2026-11-15T10:00:00Z", "coin": "ETH/EUR", "open": 100.0, "high": 110.0, "low": 90.0, "close": 105.0, "volume": 10.0}],
        "2026-11-15T10:00:00Z",
    )

    exit_code = main([
        "--historical-csv", str(historical),
        "--snapshot", str(snapshot),
        "--timeframe", "1d",
        "--output-dir", str(tmp_path / "combined"),
    ])

    assert exit_code == 0
    assert '"combined_sha256"' in capsys.readouterr().out
    manifest = json.loads((tmp_path / "combined" / "combined_manifest.json").read_text())
    assert manifest["rows"] == 2


def test_combine_can_prefer_snapshot_at_historical_overlap(tmp_path):
    historical = tmp_path / "historical.csv"
    pd.DataFrame([{
        "timestamp": "2026-11-14T00:00:00Z", "symbol": "ETH/EUR",
        "open": 100.0, "high": 110.0, "low": 90.0, "close": 105.0, "volume": 10.0,
    }]).to_csv(historical, index=False)
    snapshot = _snapshot(
        tmp_path,
        "snapshot-1",
        [{"timestamp": "2026-11-14T10:00:00Z", "coin": "ETH/EUR", "open": 100.0, "high": 120.0, "low": 90.0, "close": 106.0, "volume": 10.0}],
        "2026-11-14T10:00:00Z",
    )

    result = combine_training_data(
        historical,
        [snapshot],
        tmp_path / "combined",
        timeframe="1d",
        prefer_snapshot_overlap=True,
    )

    combined = pd.read_csv(tmp_path / "combined" / "training_data.csv")
    assert len(combined) == 1
    assert combined.iloc[0]["high"] == 120.0
    assert combined.iloc[0]["close"] == 106.0
    assert result["overlap_rows"] == 1
