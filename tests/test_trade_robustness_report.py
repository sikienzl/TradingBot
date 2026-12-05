"""Tests for the read-only trade journal robustness report."""

import json
import random

import pytest

from scripts import trade_robustness_report as report_script

HEADER = "timestamp,coin,action,pnl_pct\n"


def _journal(tmp_path, pcts, coin="ETH"):
    lines = [HEADER]
    for pct in pcts:
        lines.append(f"2026-12-01T00:00:00+00:00,{coin},buy,0.0\n")
        lines.append(f"2026-12-01T00:02:00+00:00,{coin},sell,{pct}\n")
    path = tmp_path / "journal.csv"
    path.write_text("".join(lines), encoding="utf-8")
    return path


def _winning_pcts(n=200, seed=5):
    rng = random.Random(seed)
    return [round(rng.gauss(0.8, 0.3), 4) for _ in range(n)]


def test_load_sell_returns_reads_percent_and_counts_skips(tmp_path):
    path = tmp_path / "j.csv"
    path.write_text(
        HEADER
        + "t,ETH,buy,0\n"
        + "t,ETH,sell,0.5\n"
        + "t,BTC,sell,1.0\n"
        + "t,ETH,sell,\n"
        + "t,ETH,sell,nan\n"
        + "t,ETH,SELL,-0.25\n",
        encoding="utf-8",
    )
    returns, skipped = report_script.load_sell_returns(path, coin="eth")
    assert returns == pytest.approx([0.005, -0.0025])
    assert skipped == {"not_sell": 1, "wrong_coin": 1, "missing_pnl_pct": 2}


def test_gross_edge_disappears_after_costs(tmp_path, capsys):
    path = _journal(tmp_path, _winning_pcts())
    assert report_script.main([str(path), "--resamples", "300", "--require-edge"]) == 0
    out = capsys.readouterr().out
    assert "edge supported       : YES" in out
    code = report_script.main(
        [str(path), "--resamples", "300", "--round-trip-cost-pct", "1.0", "--require-edge"]
    )
    assert code == report_script.EXIT_NO_EDGE
    assert "edge supported       : NO" in capsys.readouterr().out


def test_json_output_is_machine_readable(tmp_path, capsys):
    path = _journal(tmp_path, _winning_pcts(60))
    assert report_script.main([str(path), "--json", "--resamples", "200"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["trades"] == 60
    assert data["skipped_rows"]["not_sell"] == 60
    assert data["first_half_mean"] is not None


def test_too_few_trades_is_reported_without_an_edge(tmp_path, capsys):
    path = _journal(tmp_path, [0.5])
    assert report_script.main([str(path), "--require-edge"]) == report_script.EXIT_NO_EDGE
    assert "trades analysed      : 1" in capsys.readouterr().out


def test_bad_arguments_and_missing_file_exit_with_two(tmp_path, capsys):
    path = _journal(tmp_path, [0.5, 0.4])
    assert report_script.main([str(path), "--round-trip-cost-pct", "-1"]) == 2
    assert report_script.main([str(tmp_path / "missing.csv")]) == 2
    assert "error:" in capsys.readouterr().err
