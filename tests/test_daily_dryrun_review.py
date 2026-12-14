from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from src.task_status import read_task_status, task_exit_code, task_last_run_age_seconds

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "scripts" / "daily_dryrun_review.py"
SPEC = importlib.util.spec_from_file_location(
    "daily_dryrun_review", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
daily_dryrun_review = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(daily_dryrun_review)


def test_read_ai_state_includes_extended_fields(tmp_path: Path) -> None:
    state_file = tmp_path / "ai_state.json"
    state_file.write_text(
        """
{
  "model": "gpt-5.4",
  "monthly_calls": 12,
  "daily_calls": 2,
  "monthly_spend_usd": 0.345,
  "last_run_at": "2026-06-06T10:00:00+00:00",
  "last_suggestion": {
    "changes": {"reentry_cooldown_seconds": 600},
    "mode": "shadow",
    "risk_level": "low"
  },
  "last_error": ""
}
""".strip(),
        encoding="utf-8",
    )

    state = daily_dryrun_review._read_ai_state(str(state_file))

    assert state["available"] is True
    assert state["model"] == "gpt-5.4"
    assert state["monthly_calls"] == 12
    assert state["last_suggestion"]["changes"]["reentry_cooldown_seconds"] == 600


def test_build_html_contains_primary_and_benchmark_sections() -> None:
    report = {
        "generated_at_utc": "2026-06-06T12:00:00Z",
        "lookback_hours": 24,
        "trades": {
            "buys": 3,
            "closed_trades": 2,
            "wins": 1,
            "losses": 1,
            "break_even": 0,
            "win_rate_pct": 50.0,
            "realized_pnl": 0.123456,
            "avg_pnl_per_trade": 0.061728,
        },
        "log_activity": {
            "buy_attempts": 6,
            "reentry_blocks": 2,
            "momentum_blocks": 1,
            "reentry_block_ratio": 0.3333,
            "error_lines": 0,
        },
        "ai_copilot": {
            "available": True,
            "model": "gpt-5.4",
            "daily_calls": 2,
            "monthly_calls": 20,
            "monthly_spend_usd": 0.42,
            "consecutive_errors": 0,
            "last_run_at": "2026-06-06T11:00:00Z",
            "last_applied_at": "",
            "last_estimated_cost_usd": 0.0012,
            "last_suggestion": {"changes": {"min_entry_score": 66}, "mode": "shadow", "risk_level": "low", "confidence": 0.8},
            "last_applied_changes": {},
            "last_error": "",
        },
        "ai_benchmark": {
            "available": True,
            "model": "gpt-5-mini",
            "daily_calls": 2,
            "monthly_calls": 20,
            "monthly_spend_usd": 0.08,
            "consecutive_errors": 0,
            "last_run_at": "2026-06-06T11:00:00Z",
            "last_applied_at": "",
            "last_estimated_cost_usd": 0.0004,
            "last_suggestion": {"changes": {"reentry_cooldown_seconds": 600}, "mode": "shadow", "risk_level": "low", "confidence": 0.75},
            "last_applied_changes": {},
            "last_error": "",
        },
    }

    html_report = daily_dryrun_review._build_html(report)

    assert "Daily Dry-Run Review" in html_report
    assert "AI Copilot Comparison" in html_report
    assert "gpt-5.4" in html_report
    assert "gpt-5-mini" in html_report
    assert "reentry_cooldown_seconds" in html_report


def test_review_counts_break_even_separately():
    rows = [
        {"action": "sell", "timestamp": "2026-06-06T11:00:00Z", "pnl_base": value}
        for value in ("1", "-1", "0")
    ]
    report = daily_dryrun_review._review_trades(
        rows, datetime(2026, 6, 6, tzinfo=UTC),
    )
    assert (report["wins"], report["losses"], report["break_even"]) == (1, 1, 1)
    assert report["win_rate_pct"] == 33.3333


def run_wrapper(tmp_path: Path, lookback_hours: str) -> subprocess.CompletedProcess[str]:
    """Run the real scheduled wrapper with output redirected into ``tmp_path``."""
    env = {
        **os.environ,
        "PYTHON_BIN": sys.executable,
        "DAILY_REVIEW_OUT_DIR": str(tmp_path),
        "DAILY_REVIEW_LOOKBACK_HOURS": lookback_hours,
    }
    return subprocess.run(
        ["bash", str(ROOT / "scripts" / "run_daily_dryrun_review.sh")],
        env=env, check=False, capture_output=True, text=True,
    )


def test_scheduled_wrapper_records_successful_run_status(tmp_path: Path) -> None:
    completed = run_wrapper(tmp_path, "24")

    assert completed.returncode == 0, completed.stderr
    assert (tmp_path / "latest_review.json").is_file()

    status = read_task_status(tmp_path / "latest_status.env")
    assert status is not None
    assert task_exit_code(status) == 0
    age = task_last_run_age_seconds(status)
    assert age is not None and 0.0 <= age < 120.0
    assert float(status["started_unixtime"]) <= float(status["finished_unixtime"])


def test_scheduled_wrapper_records_failed_run_status(tmp_path: Path) -> None:
    # An unusable --lookback-hours makes argparse exit 2, which is exactly the
    # silent failure the status marker exists to make alertable.
    completed = run_wrapper(tmp_path, "not-a-number")

    assert completed.returncode == 2
    assert not (tmp_path / "latest_review.json").exists()

    status = read_task_status(tmp_path / "latest_status.env")
    assert status is not None
    assert task_exit_code(status) == 2
    assert task_last_run_age_seconds(status) is not None


def test_parse_ts_handles_z_suffix_and_naive_timestamp():
    parsed_z = daily_dryrun_review._parse_ts("2026-06-06T11:00:00Z")
    parsed_naive = daily_dryrun_review._parse_ts("2026-06-06 11:00:00")

    assert parsed_z == datetime(2026, 6, 6, 11, 0, tzinfo=UTC)
    assert parsed_naive == datetime(2026, 6, 6, 11, 0, tzinfo=UTC)


def test_parse_ts_rejects_malformed_value():
    assert daily_dryrun_review._parse_ts("not-a-timestamp") is None


def test_to_float_uses_default_for_missing_and_invalid_values():
    assert daily_dryrun_review._to_float(None, 4.5) == 4.5
    assert daily_dryrun_review._to_float("", 4.5) == 4.5
    assert daily_dryrun_review._to_float("invalid", 4.5) == 4.5
    assert daily_dryrun_review._to_float("3.25", 4.5) == 3.25


def test_review_trades_filters_by_cutoff():
    cutoff = datetime(2026, 6, 6, 10, 0, tzinfo=UTC)
    rows = [
        {"action": "buy", "timestamp": "2026-06-06T09:59:00Z", "pnl_base": "100"},
        {"action": "buy", "timestamp": "2026-06-06T11:00:00Z", "pnl_base": "100"},
        {"action": "sell", "timestamp": "2026-06-06T12:00:00Z", "pnl_base": "-2.5"},
        {"action": "sell", "timestamp": "malformed", "pnl_base": "50"},
    ]

    report = daily_dryrun_review._review_trades(rows, cutoff)

    assert report["buys"] == 1
    assert report["closed_trades"] == 1
    assert report["realized_pnl"] == -2.5
