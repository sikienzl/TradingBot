import json

import pandas as pd
import pytest

from scripts.build_training_snapshot import build_training_snapshot, main


def _write_training_csv(path):
    pd.DataFrame(
        {
            "timestamp": [
                "2026-12-15T10:00:00Z",
                "2026-12-15T11:00:00Z",
                "2026-12-15T12:00:00Z",
                "2026-12-16T10:00:00Z",
            ],
            "coin": ["ETH/EUR"] * 4,
            "close": [100.0, 101.0, 102.0, 103.0],
        }
    ).to_csv(path, index=False)


def test_build_training_snapshot_creates_manifest_and_audit(tmp_path):
    source = tmp_path / "source.csv"
    output = tmp_path / "snapshot"
    _write_training_csv(source)

    result = build_training_snapshot(
        source,
        output,
        cutoff="2026-12-15T12:00:00Z",
    )

    assert result["status"] == "ok"
    assert result["manifest"]["rows"] == 3
    assert result["snapshot_audit"]["rows"] == 3
    assert (output / "training_data.csv").is_file()
    assert json.loads((output / "snapshot_manifest.json").read_text())["rows"] == 3


def test_build_training_snapshot_refuses_market_audit_error(tmp_path, monkeypatch):
    source = tmp_path / "source.csv"
    output = tmp_path / "snapshot"
    market_dir = tmp_path / "market"
    market_dir.mkdir()
    _write_training_csv(source)

    import scripts.build_training_snapshot as workflow

    monkeypatch.setattr(
        workflow,
        "audit_market_data",
        lambda _path: {"status": "error", "errors": ["missing data"]},
    )

    with pytest.raises(ValueError, match="public market data audit failed"):
        build_training_snapshot(
            source,
            output,
            cutoff="2026-12-15T12:00:00Z",
            market_data_dir=market_dir,
        )
    assert not output.exists()


def test_build_training_snapshot_allows_explicit_market_audit_override(tmp_path, monkeypatch):
    source = tmp_path / "source.csv"
    output = tmp_path / "snapshot"
    market_dir = tmp_path / "market"
    market_dir.mkdir()
    _write_training_csv(source)

    import scripts.build_training_snapshot as workflow

    monkeypatch.setattr(
        workflow,
        "audit_market_data",
        lambda _path: {"status": "error", "errors": ["missing data"]},
    )

    result = build_training_snapshot(
        source,
        output,
        cutoff="2026-12-15T12:00:00Z",
        market_data_dir=market_dir,
        require_market_audit_ok=False,
    )

    assert result["status"] == "ok"
    assert result["market_audit"]["status"] == "error"


def test_snapshot_workflow_cli_prints_json(tmp_path, capsys):
    source = tmp_path / "source.csv"
    output = tmp_path / "snapshot"
    _write_training_csv(source)

    exit_code = main(
        [
            "--data-path",
            str(source),
            "--output-dir",
            str(output),
            "--cutoff",
            "2026-12-15T12:00:00Z",
        ]
    )

    assert exit_code == 0
    assert '"snapshot_audit"' in capsys.readouterr().out
