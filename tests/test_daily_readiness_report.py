from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from src.daily_readiness import build_daily_readiness
from src.task_status import read_task_status, task_exit_code

ROOT = Path(__file__).resolve().parents[1]


def write_market(path: Path, first: datetime, last: datetime) -> None:
    path.mkdir(parents=True, exist_ok=True)
    rows = []
    stamp = first
    while stamp <= last:
        rows.append((stamp.isoformat(), "ADA/EUR"))
        stamp = stamp.__class__.fromtimestamp(stamp.timestamp() + 60, UTC)
    (path / "tickers.csv").write_text(
        "observed_at_utc,symbol\n" + "".join(f"{stamp},ADA/EUR\n" for stamp, _ in rows),
        encoding="utf-8",
    )
    (path / "candles_1m.csv").write_text(
        "timestamp_utc,symbol\n" + "".join(f"{stamp},ADA/EUR\n" for stamp, _ in rows),
        encoding="utf-8",
    )


def test_daily_readiness_ready_for_dry_run_with_continuous_data(monkeypatch, tmp_path):
    market = tmp_path / "market"
    now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    write_market(market, datetime(2026, 12, 10, 12, 0, tzinfo=UTC), datetime(2026, 12, 13, 11, 59, tzinfo=UTC))
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setenv("TRADING_MARKET_DATA_DIR", str(market))
    monkeypatch.setenv("TRADING_MARKET_DATA_MAX_AGE_SECONDS", "900")
    monkeypatch.setenv("TRADING_MARKET_MIN_COLLECTION_DAYS", "3")
    monkeypatch.setenv("TRADING_READINESS_TARGET_DATE", "2026-12-13")
    monkeypatch.delenv("HAILO_HEALTH_URL", raising=False)

    report = build_daily_readiness(now=now)

    assert report["ready"] is True
    assert report["market"]["gap_minutes"] == 0
    assert report["market"]["collection_days"] >= 3


def test_daily_readiness_stays_not_ready_before_target(monkeypatch, tmp_path):
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setenv("TRADING_MARKET_DATA_DIR", str(tmp_path / "missing"))
    monkeypatch.setenv("TRADING_READINESS_TARGET_DATE", "2026-12-16")
    monkeypatch.delenv("HAILO_HEALTH_URL", raising=False)

    report = build_daily_readiness(now=datetime(2026, 12, 13, 12, 0, tzinfo=UTC))

    assert report["ready"] is False
    assert any(item["name"] == "collection_target_date" and not item["passed"] for item in report["items"])


def test_daily_readiness_cli_writes_json_and_text(tmp_path):
    env = dict(os.environ)
    env.update({
        "DRY_RUN": "true",
        "TRADING_MARKET_DATA_DIR": str(tmp_path / "missing"),
        "TRADING_READINESS_TARGET_DATE": "2026-12-16",
    })
    out_json = tmp_path / "latest_readiness.json"
    out_txt = tmp_path / "latest_readiness.txt"
    completed = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "daily_readiness_report.py"), "--json",
         "--output-json", str(out_json), "--output-txt", str(out_txt)],
        env=env, check=False, capture_output=True, text=True,
    )

    assert completed.returncode == 1
    assert out_json.is_file()
    assert out_txt.is_file()
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["ready"] is False


def test_scheduled_wrapper_writes_status_marker(tmp_path):
    env = dict(os.environ)
    env.update({
        "PYTHON_BIN": sys.executable,
        "DAILY_READINESS_OUT_DIR": str(tmp_path),
        "DRY_RUN": "true",
        "TRADING_MARKET_DATA_DIR": str(tmp_path / "missing"),
        "TRADING_READINESS_TARGET_DATE": "2026-12-16",
    })
    completed = subprocess.run(
        ["bash", str(ROOT / "scripts" / "run_daily_readiness_report.sh")],
        env=env, check=False, capture_output=True, text=True,
    )

    assert completed.returncode == 1
    status = read_task_status(tmp_path / "latest_status.env")
    assert status is not None
    assert task_exit_code(status) == 1
