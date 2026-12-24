"""Guard the Prometheus alert rules against the metrics we actually export.

An alert that references a metric name no exporter emits never fires, which is
worse than no alert at all because it looks like coverage. These tests parse
``deploy/trading-alerts.yml`` with a minimal line parser (no YAML dependency)
and check the scheduled-task and capacity rules against the real output of
``scripts/export_operational_health.py``.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from scripts.export_operational_health import render_metrics
from src.scorecard_gate import scorecard_gate_settings

ROOT = Path(__file__).resolve().parents[1]
ALERTS_FILE = ROOT / "deploy" / "trading-alerts.yml"
NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)

_ALERT_RE = re.compile(r"^\s*-\s+alert:\s+(\S+)\s*$", re.MULTILINE)
_EXPR_RE = re.compile(r"^\s*expr:\s+(.*?)\s*$")
_IDENTIFIER_RE = re.compile(r"\btrading_[a-z0-9_]+\b")


def parse_alerts(path: Path = ALERTS_FILE) -> dict[str, str]:
    """Map each alert name to its PromQL expression."""
    alerts: dict[str, str] = {}
    current: str | None = None
    for line in path.read_text(encoding="utf-8").splitlines():
        alert_match = _ALERT_RE.match(line)
        if alert_match:
            current = alert_match.group(1)
            continue
        expr_match = _EXPR_RE.match(line)
        if expr_match and current is not None:
            alerts[current] = expr_match.group(1)
            current = None
    return alerts


def render(
    tmp_path: Path,
    gate_env: dict[str, str],
    *,
    dry_run: bool,
    model_release_root: str | None = None,
    fill_mismatch_streak: int = 0,
) -> str:
    """Operational-health exporter output for one deployment configuration."""
    marker = tmp_path / "latest_status.env"
    marker.write_text(
        "exit_code=0\nfinished_unixtime=1764000000\n", encoding="utf-8")
    history = write_pass_history(tmp_path, mismatch_streak=fill_mismatch_streak)
    return render_metrics(
        tmp_path / "STOP", "http://localhost:18001/health",
        tmp_path / "signal.json", tmp_path / "journal.csv", tmp_path / "bot.log",
        tmp_path / "market",
        task_status_files={"daily_review": marker},
        disk_paths=[str(tmp_path)],
        analytics_db_url="postgresql://localhost/analytics",
        database_probe=lambda _url: 1024,
        now=NOW,
        health_probe=lambda *_args, **_kwargs: _Ok(),
        scorecard_gate=scorecard_gate_settings(gate_env),
        deployment_env_file=write_deployment_env(tmp_path, dry_run=dry_run),
        fill_report_file=write_fill_marker(tmp_path),
        fill_history_file=history,
        retention_report_file=write_retention_marker(tmp_path, fill_store=history),
        inference_stats_file=write_inference_stats_marker(tmp_path),
        model_release_root=(
            str(write_release_root(tmp_path))
            if model_release_root is None else model_release_root
        ),
        shared_safety_health_file=str(write_shared_marker(tmp_path)),
    )


def write_release_root(
    tmp_path: Path, *, release_id: str = "release-1", tamper: str | None = None
) -> Path:
    """Promote a paired model release into a throwaway root and return that root.

    Built with the real promotion command so the exporter is tested against a
    manifest the runtime would actually accept, not a hand-written one.
    """
    from src.model_release import promote_release

    artifacts = tmp_path / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "cpu.cbm").write_bytes(b"cpu model")
    (artifacts / "model.hef").write_bytes(b"hailo model")
    validation = {
        "rows": 250,
        "accuracy": 0.8,
        "macro_f1": 0.7,
        "threshold_macro_f1": 0.68,
        "threshold_coverage": 0.62,
    }
    label_map = {"verkaufen": 0, "halten": 1, "kaufen": 2}
    (artifacts / "cpu.json").write_text(json.dumps({
        "feature_contract": "hailo",
        "features": ["rsi", "macd"],
        "label_map": label_map,
        "training_data_sha256": "a" * 64,
        "label_horizon": 6,
        "train_rows": 1000,
        "validation_rows": 250,
        "validation": validation,
    }), encoding="utf-8")
    (artifacts / "hailo.json").write_text(json.dumps({
        "feature_contract": "hailo",
        "features": ["rsi", "macd"],
        "label_map": label_map,
        "data_provenance": {
            "training_data_sha256": "a" * 64,
            "label_map": label_map,
            "label_horizon": 6,
            "train_rows": 1000,
            "validation_rows": 250,
        },
        "validation": validation,
    }), encoding="utf-8")
    root = tmp_path / "models"
    release = promote_release(
        root, release_id,
        artifacts / "cpu.cbm", artifacts / "cpu.json",
        artifacts / "model.hef", artifacts / "hailo.json",
    )
    if tamper == "checksum":
        (release / "cpu" / "catboost_model.cbm").write_bytes(b"swapped")
    elif tamper == "missing":
        (release / "hailo" / "model.hef").unlink()
    return root


def write_fill_marker(tmp_path: Path, *, age: timedelta = timedelta(minutes=10)) -> Path:
    """Fill reconciliation marker as ``scripts/reconcile_fills.py`` writes it."""
    stamp = datetime(2026, 11, 25, 12, 0, tzinfo=UTC) - age
    marker = tmp_path / "fill_reconciliation.env"
    marker.write_text(
        "SCHEMA_VERSION=1\nSTATUS=complete\nREASON=reconciled\n"
        f"CHECKED_AT_UNIXTIME={int(stamp.timestamp())}\nLOOKBACK_DAYS=30\n"
        "JOURNAL_ROWS=4\nORDERS=4\nMATCHED=3\nPARTIAL_FILLS=1\nUNMATCHED=0\n"
        "NOT_CHECKABLE=0\nQUANTITY_MISMATCH=0\nFEE_MISMATCH=0\nEXCHANGE_CALLS=2\n"
        "EXCHANGE_ERRORS=0\nJOURNAL_QUANTITY_BASE=1.00000000\n"
        "EXCHANGE_QUANTITY_BASE=1.00000000\nJOURNAL_FEE_BASE=2.00000000\n"
        "EXCHANGE_FEE_BASE=2.00000000\n",
        encoding="utf-8",
    )
    return marker


def write_retention_marker(
    tmp_path: Path,
    *,
    age: timedelta = timedelta(hours=9),
    fill_store: Path | None = None,
) -> Path:
    """Retention run summary as ``scripts/prune_jsonl_stores.py`` writes it.

    The store paths point at real files in ``tmp_path`` because the exporter
    reports the current size of each store, not a size from the marker. The
    ``news_bytes``/``verdict_bytes`` counters in the marker deliberately say 20
    while the files are 19 bytes, so a test can tell the two apart.

    ``fill_store`` lets a caller reuse the pass history it built itself; the fill
    store is the same file the reconciliation writers append to, so this helper
    must never overwrite it.
    """
    stamp = datetime(2026, 11, 25, 12, 0, tzinfo=UTC) - age
    news_store = tmp_path / "research_news_items.jsonl"
    news_store.write_text('{"record_id":"n1"}\n', encoding="utf-8")
    verdict_store = tmp_path / "verdict_history.jsonl"
    verdict_store.write_text('{"record_id":"v1"}\n', encoding="utf-8")
    if fill_store is None:
        fill_store = tmp_path / "pass_history.jsonl"
        fill_store.write_text('{"record_id":"pass:1"}\n', encoding="utf-8")
    marker = tmp_path / "retention.env"
    marker.write_text(
        "schema_version=1\nstatus=complete\nreason=ok\nexit_code=0\n"
        f"started_unixtime={int(stamp.timestamp())}\n"
        f"finished_unixtime={int(stamp.timestamp())}\nbackups_kept=1\n"
        f"news_enabled=1\nnews_path={news_store}\nnews_days=180\n"
        "news_min_records=8192\nnews_scanned=1\nnews_pruned=0\nnews_kept=1\n"
        "news_undated=0\nnews_malformed=0\nnews_records=1\nnews_bytes=20\n"
        "news_error=\n"
        f"verdict_enabled=1\nverdict_path={verdict_store}\nverdict_days=730\n"
        "verdict_min_records=512\nverdict_scanned=1\nverdict_pruned=0\n"
        "verdict_kept=1\nverdict_undated=0\nverdict_malformed=0\n"
        "verdict_records=1\nverdict_bytes=20\nverdict_error=\n"
        f"fill_enabled=1\nfill_path={fill_store}\nfill_days=90\n"
        "fill_min_records=1024\nfill_scanned=3\nfill_pruned=0\nfill_kept=3\n"
        "fill_undated=0\nfill_malformed=0\nfill_records=3\nfill_bytes=42\n"
        "fill_error=\n",
        encoding="utf-8",
    )
    return marker


def write_pass_history(
    tmp_path: Path, *, mismatch_streak: int = 0, age: timedelta = timedelta(minutes=10)
) -> Path:
    """Fill reconciliation pass history as ``src.fill_reconciliation_history`` writes it.

    Built with the real appender so the exporter is tested against the record
    shape the writers actually produce. The passes are stamped backwards from
    ``NOW`` at the hourly timer interval, and the newest ``mismatch_streak`` of
    them find a quantity mismatch, which is the shape the streak and age alerts
    key on.
    """
    from src.fill_reconciliation_history import append_pass_record

    stamp = datetime(2026, 11, 25, 12, 0, tzinfo=UTC) - age
    path = tmp_path / "pass_history.jsonl"
    total = 4
    for index in range(total):
        checked = stamp - timedelta(hours=total - 1 - index)
        mismatched = index >= total - mismatch_streak
        append_pass_record(
            str(path),
            {
                "complete": True,
                "reason": "reconciled",
                "checked_at": checked,
                "lookback_days": 30,
                "journal_rows": 4,
                "orders": 4,
                "counts": {"matched": 3, "partial_fill": 1},
                "quantity_mismatch": 1 if mismatched else 0,
                "fee_mismatch": 0,
                "exchange_calls": 2,
                "exchange_errors": 0,
                "journal_quantity_base": 1.0,
                "exchange_quantity_base": 0.5 if mismatched else 1.0,
                "journal_fee_base": 2.0,
                "exchange_fee_base": 2.0,
            },
        )
    return path


def write_inference_stats_marker(
    tmp_path: Path, *, age: timedelta = timedelta(minutes=2)
) -> Path:
    """Inference backend counters as ``src.inference_decision_stats`` writes them."""
    stamp = datetime(2026, 11, 25, 12, 0, tzinfo=UTC) - age
    path = tmp_path / "backend_stats.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "updated_utc": stamp.isoformat(),
                "last_backend": "hailo",
                "decisions": {"hailo": 8, "cpu": 2},
            }
        ),
        encoding="utf-8",
    )
    return path


def write_shared_marker(
    tmp_path: Path,
    *,
    enabled: bool = True,
    store_up: bool = True,
    state_present: bool = True,
    state_fresh: bool = True,
    kill_switch: bool = False,
    pending: bool = False,
    age: timedelta = timedelta(minutes=2),
) -> Path:
    """Shared-safety status marker as ``src.shared_safety_health`` writes it.

    Built with the real writer so the exporter is tested against the marker the
    bot actually publishes, including the ``checked_unixtime`` the age gauge and
    the availability alert key on.
    """
    from src.shared_safety_health import SharedSafetyHealth, write_health_marker

    path = tmp_path / "shared_safety.env"
    write_health_marker(str(path), SharedSafetyHealth(
        enabled=int(enabled),
        store_up=int(store_up),
        status_present=1,
        state_present=int(state_present),
        state_fresh=int(state_fresh),
        kill_switch_active=int(kill_switch),
        pending_order=int(pending),
        checked_at=datetime(2026, 11, 25, 12, 0, tzinfo=UTC) - age,
        reason="shared store reachable",
    ))
    return path


def exported_metric_names(tmp_path: Path) -> set[str]:
    """Metric families the operational-health exporter really emits.

    Rendered with a mismatch streak, because the streak-dependent gauges only
    exist while one is running - an alert keyed on them is still a real alert.
    """
    body = render(
        tmp_path,
        {"SCORECARD_STATUS_JSON": str(tmp_path / "absent.json")},
        dry_run=False,
        fill_mismatch_streak=3,
    )
    return set(re.findall(r"^# TYPE (\S+) gauge$", body, re.MULTILINE))


def gauge_values(body: str) -> dict[str, float]:
    """Sample values emitted by the exporter, keyed by metric name."""
    return {
        match.group(1): float(match.group(2))
        for match in re.finditer(
            r"^(trading_\S+)(?: \S+)? ([0-9.eE+-]+)$", body, re.MULTILINE
        )
    }


def write_deployment_env(tmp_path: Path, *, dry_run: bool) -> Path:
    """The deployment ``.env`` the exporter reads ``DRY_RUN`` from."""
    env_file = tmp_path / "deployment.env"
    env_file.write_text(
        f"DRY_RUN={'true' if dry_run else 'false'}\n"
        "TRADING_CLUSTER_SHARED_SAFETY_ENABLED=true\n", encoding="utf-8")
    return env_file


def write_scorecard_marker(tmp_path: Path, *, verdict: str, age: timedelta) -> Path:
    """A weekly scorecard marker as ``scripts/run_weekly_scorecard.sh`` writes it."""
    stamp = datetime(2026, 11, 25, 12, 0, tzinfo=UTC) - age
    marker = tmp_path / "latest_scorecard.env"
    marker.write_text(
        f"TIMESTAMP_UTC={stamp.isoformat()}\nRUN_MODE=standard\nVERDICT={verdict}\n",
        encoding="utf-8",
    )
    return marker


class _Ok:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None


NEW_ALERTS = {
    "TradingScheduledTaskFailed": "trading_task_last_exit_code != 0",
    "TradingScheduledTaskMarkerMissing": "trading_task_status_present == 0",
    "TradingScheduledTaskStale": "trading_task_last_run_age_seconds > 172800",
    "TradingTuningCycleApplyBlocked": (
        'trading_task_last_exit_code{task="weekly_tuning"} == 3'
    ),
    "TradingDiskSpaceLow": "trading_disk_free_bytes < 1073741824",
    "TradingDiskUsedPercentHigh": "trading_disk_used_percent > 90",
    "TradingAnalyticsDatabaseUnavailable": (
        "trading_analytics_database_enabled == 1 "
        "and trading_analytics_database_up == 0"
    ),
    "TradingLiveModeScorecardGateBlocked": (
        "trading_scorecard_gate_enabled == 1 "
        "and trading_scorecard_gate_live_enabled == 1 "
        "and trading_scorecard_gate_allowed == 0"
    ),
    "TradingLiveModeWithoutScorecardGate": (
        "trading_scorecard_gate_enabled == 0 "
        "and trading_scorecard_gate_live_enabled == 1"
    ),
    "TradingFillReconciliationMismatch": "trading_fill_reconciliation_mismatches > 0",
    "TradingFillReconciliationIncomplete": (
        "trading_fill_reconciliation_enabled == 1 "
        "and trading_fill_reconciliation_complete == 0"
    ),
    "TradingFillReconciliationStale": (
        "trading_fill_reconciliation_enabled == 1 "
        "and trading_fill_reconciliation_age_seconds > 10800"
    ),
    "TradingFillReconciliationMarkerMissing": (
        "trading_fill_reconciliation_enabled == 1 "
        "and trading_fill_reconciliation_present == 0"
    ),
    "TradingFillReconciliationMismatchStreak": (
        "trading_fill_reconciliation_mismatch_streak > 6"
    ),
    "TradingFillReconciliationMismatchPersisting": (
        "trading_fill_reconciliation_mismatch_age_seconds > 86400"
    ),
    "TradingFillReconciliationHistoryMissing": (
        "trading_fill_reconciliation_enabled == 1 "
        "and trading_fill_reconciliation_history_never_reconciled == 1"
    ),
    "TradingFillReconciliationHistoryStale": (
        "trading_fill_reconciliation_enabled == 1 "
        "and trading_fill_reconciliation_history_age_seconds > 10800"
    ),
    "TradingJsonlStoreOverRetentionGuard": "trading_jsonl_store_bytes > 268435456",
    "TradingJsonlStoreGrowing": "trading_jsonl_store_bytes > 16777216",
    "TradingInferenceBackendCountersMissing": (
        "trading_inference_model_enabled == 1 "
        "and trading_inference_stats_present == 0"
    ),
    "TradingInferenceBackendFallback": (
        'trading_inference_expected_backend_hailo == 1 '
        'and (trading_inference_backend_share{backend="cpu"} + '
        'trading_inference_backend_share{backend="rules_only"}) > 0.5'
    ),
    "TradingInferenceRulesOnlyDecisions": (
        'trading_inference_backend_share{backend="rules_only"} > 0.05'
    ),
    "TradingModelReleaseMissing": (
        "trading_model_release_enabled == 1 "
        "and trading_model_release_present == 0"
    ),
    "TradingModelReleaseArtifactMismatch": "trading_model_release_artifacts_ok == 0",
    "TradingSharedSafetyStoreUnavailable": (
        "trading_shared_safety_enabled == 1 "
        "and (trading_shared_safety_status_present == 0 "
        "or trading_shared_safety_status_age_seconds > 300 "
        "or trading_shared_safety_store_up == 0)"
    ),
    "TradingSharedSafetyStateUnknown": (
        "trading_shared_safety_enabled == 1 "
        "and (trading_shared_safety_state_present == 0 "
        "or trading_shared_safety_state_fresh == 0)"
    ),
    "TradingSharedKillSwitchActive": (
        "trading_shared_safety_enabled == 1 "
        "and trading_shared_safety_kill_switch_active == 1"
    ),
    "TradingSharedSafetyPendingOrder": (
        "trading_shared_safety_enabled == 1 "
        "and trading_shared_safety_pending_order == 1"
    ),
    "TradingAlertRelayPreflightFailed": (
        'trading_task_last_exit_code{task="alert_relay_preflight"} != 0'
    ),
}


def test_new_alerts_exist_with_expected_expressions() -> None:
    alerts = parse_alerts()
    for name, expr in NEW_ALERTS.items():
        assert alerts[name] == expr


def test_new_alerts_only_reference_exported_metrics(tmp_path) -> None:
    exported = exported_metric_names(tmp_path)
    alerts = parse_alerts()
    for name in NEW_ALERTS:
        used = set(_IDENTIFIER_RE.findall(alerts[name]))
        assert used, f"{name} references no trading metric"
        unknown = used - exported
        assert not unknown, f"{name} references unexported metrics: {sorted(unknown)}"


def gate_env(tmp_path: Path, marker: Path | None) -> dict[str, str]:
    """Gate settings pointing at the marker under test, nothing else."""
    absent = str(tmp_path / "absent.json")
    return {
        "SCORECARD_STATUS_JSON": marker if marker is not None else absent,
        "SCORECARD_STATUS_ENV": absent,
    }


def test_live_gate_gauges_report_blocked_when_marker_missing(tmp_path) -> None:
    body = render(tmp_path, gate_env(tmp_path, None), dry_run=False)
    values = gauge_values(body)
    assert values["trading_scorecard_gate_enabled"] == 1
    assert values["trading_scorecard_gate_live_enabled"] == 1
    assert values["trading_scorecard_gate_allowed"] == 0
    assert "trading_scorecard_gate_age_seconds" not in values


def test_live_gate_gauges_report_blocked_for_stale_go(tmp_path) -> None:
    marker = write_scorecard_marker(
        tmp_path, verdict="GO", age=timedelta(days=10))
    values = gauge_values(render(tmp_path, gate_env(tmp_path, str(marker)),
                                 dry_run=False))
    assert values["trading_scorecard_gate_allowed"] == 0
    assert values["trading_scorecard_gate_age_seconds"] >= 864000


def test_live_gate_gauges_report_allowed_for_fresh_go(tmp_path) -> None:
    marker = write_scorecard_marker(
        tmp_path, verdict="GO", age=timedelta(hours=2))
    values = gauge_values(render(tmp_path, gate_env(tmp_path, str(marker)),
                                 dry_run=False))
    assert values["trading_scorecard_gate_allowed"] == 1
    assert 7000 < values["trading_scorecard_gate_age_seconds"] < 7300


def test_dry_run_profile_cannot_match_live_alerts(tmp_path) -> None:
    """A simulated deployment publishes live_enabled 0, so both alerts stay off."""
    body = render(tmp_path, gate_env(tmp_path, None), dry_run=True)
    values = gauge_values(body)
    assert values["trading_scorecard_gate_live_enabled"] == 0
    assert values["trading_scorecard_gate_allowed"] == 0


def test_disabled_gate_is_visible_as_gate_enabled_zero(tmp_path) -> None:
    env = gate_env(tmp_path, None)
    env["SCORECARD_GATE_ENABLED"] = "false"
    values = gauge_values(render(tmp_path, env, dry_run=False))
    assert values["trading_scorecard_gate_enabled"] == 0
    assert values["trading_scorecard_gate_live_enabled"] == 1


def fill_render(
    tmp_path: Path,
    marker: Path | None,
    *,
    dry_run: bool,
    history: Path | None = None,
) -> dict[str, float]:
    """Gauge values for one fill reconciliation marker state."""
    body = render_metrics(
        tmp_path / "STOP", "", tmp_path / "signal.json", tmp_path / "journal.csv",
        tmp_path / "bot.log",
        now=datetime(2026, 11, 25, 12, 0, tzinfo=UTC),
        scorecard_gate=scorecard_gate_settings(gate_env(tmp_path, None)),
        deployment_env_file=write_deployment_env(tmp_path, dry_run=dry_run),
        fill_report_file=marker,
        fill_history_file=history,
    )
    return gauge_values(body)


def test_fill_reconciliation_gauges_track_a_clean_recent_pass(tmp_path) -> None:
    marker = write_fill_marker(tmp_path)
    values = fill_render(tmp_path, marker, dry_run=False)
    assert values["trading_fill_reconciliation_enabled"] == 1
    assert values["trading_fill_reconciliation_present"] == 1
    assert values["trading_fill_reconciliation_complete"] == 1
    assert values["trading_fill_reconciliation_mismatches"] == 0
    assert 500 < values["trading_fill_reconciliation_age_seconds"] < 700


def test_fill_reconciliation_gauges_count_mismatches(tmp_path) -> None:
    """``quantity_mismatch`` already includes every unmatched order.

    ``src.fill_reconciliation`` increments it for a partial fill, an overfill, a
    cancelled order the journal booked, and an order the exchange does not know
    at all, so adding ``UNMATCHED`` again would alert on one order twice.
    """
    marker = tmp_path / "fill.env"
    marker.write_text(
        "STATUS=complete\nCHECKED_AT_UNIXTIME=1764079200\n"
        "QUANTITY_MISMATCH=3\nFEE_MISMATCH=2\nUNMATCHED=1\n",
        encoding="utf-8",
    )
    values = fill_render(tmp_path, marker, dry_run=False)
    assert values["trading_fill_reconciliation_mismatches"] == 5


def test_fill_reconciliation_incomplete_pass_is_reported(tmp_path) -> None:
    marker = tmp_path / "fill.env"
    marker.write_text(
        "STATUS=incomplete\nREASON=no authenticated exchange\n"
        "CHECKED_AT_UNIXTIME=1764079200\n",
        encoding="utf-8",
    )
    values = fill_render(tmp_path, marker, dry_run=False)
    assert values["trading_fill_reconciliation_complete"] == 0
    assert "trading_fill_reconciliation_mismatches" not in values


def test_paper_profile_cannot_match_fill_reconciliation_alerts(tmp_path) -> None:
    """A dry-run deployment has no exchange side, so it publishes enabled 0."""
    values = fill_render(tmp_path, None, dry_run=True)
    assert values["trading_fill_reconciliation_enabled"] == 0
    assert values["trading_fill_reconciliation_present"] == 0
    assert "trading_fill_reconciliation_complete" not in values


def test_missing_fill_marker_only_publishes_presence(tmp_path) -> None:
    values = fill_render(tmp_path, tmp_path / "absent.env", dry_run=False)
    assert values["trading_fill_reconciliation_present"] == 0
    assert "trading_fill_reconciliation_age_seconds" not in values


def test_pass_history_gauges_date_the_current_mismatch_streak(tmp_path) -> None:
    """The streak and age gauges are what the marker cannot answer."""
    history = write_pass_history(tmp_path, mismatch_streak=3)
    values = fill_render(tmp_path, write_fill_marker(tmp_path), dry_run=False,
                        history=history)
    assert values["trading_fill_reconciliation_history_present"] == 1
    assert values["trading_fill_reconciliation_history_never_reconciled"] == 0
    assert values["trading_fill_reconciliation_history_records"] == 4
    assert values["trading_fill_reconciliation_mismatch_streak"] == 3
    # The streak started two hourly passes before the newest one, which is 10
    # minutes old, so the first bad pass is just over two hours old.
    assert 7700 < values["trading_fill_reconciliation_mismatch_age_seconds"] < 7900
    assert 500 < values["trading_fill_reconciliation_history_age_seconds"] < 700


def test_clean_pass_history_reports_no_streak_and_no_age(tmp_path) -> None:
    """Without a streak there is nothing to date, so the age gauge stays absent."""
    history = write_pass_history(tmp_path)
    values = fill_render(tmp_path, write_fill_marker(tmp_path), dry_run=False,
                        history=history)
    assert values["trading_fill_reconciliation_mismatch_streak"] == 0
    assert "trading_fill_reconciliation_mismatch_age_seconds" not in values


def test_unusable_pass_history_is_reported_as_never_reconciled(tmp_path) -> None:
    """A missing or corrupt history is 'unknown', never 'everything matched'."""
    empty = tmp_path / "empty_history.jsonl"
    empty.write_text("", encoding="utf-8")
    for history in (tmp_path / "absent_history.jsonl", empty):
        values = fill_render(tmp_path, write_fill_marker(tmp_path), dry_run=False,
                            history=history)
        assert values["trading_fill_reconciliation_history_present"] == 0
        assert values["trading_fill_reconciliation_history_never_reconciled"] == 1
        assert "trading_fill_reconciliation_mismatch_streak" not in values


def test_history_gauges_are_absent_without_a_configured_history(tmp_path) -> None:
    """A host that never configured a history publishes no history gauge."""
    values = fill_render(tmp_path, write_fill_marker(tmp_path), dry_run=False)
    assert "trading_fill_reconciliation_history_present" not in values


def test_jsonl_store_gauges_report_current_store_sizes(tmp_path) -> None:
    """The size gauges come from the real files, not from the marker counters."""
    body = render(
        tmp_path,
        {"SCORECARD_STATUS_JSON": str(tmp_path / "absent.json")},
        dry_run=False,
    )
    values = gauge_values(body)
    assert values['trading_jsonl_store_bytes{store="news"}'] == 19
    assert values['trading_jsonl_store_bytes{store="verdict"}'] == 19
    assert values['trading_jsonl_store_records{store="news"}'] == 1
    assert values['trading_jsonl_store_pruned{store="verdict"}'] == 0
    # The fill store is the reconciliation pass history, which the retention
    # unit must see as a third store rather than as an unbounded file.
    assert values['trading_jsonl_store_records{store="fill"}'] == 3
    assert values['trading_jsonl_store_bytes{store="fill"}'] > 23


def test_jsonl_store_gauges_are_absent_without_a_retention_marker(tmp_path) -> None:
    """A profile that never runs retention publishes no store gauge at all."""
    body = render_metrics(
        tmp_path / "STOP", "", tmp_path / "signal.json", tmp_path / "journal.csv",
        tmp_path / "bot.log",
        now=datetime(2026, 11, 25, 12, 0, tzinfo=UTC),
        scorecard_gate=scorecard_gate_settings(gate_env(tmp_path, None)),
        deployment_env_file=write_deployment_env(tmp_path, dry_run=True),
        retention_report_file=tmp_path / "absent.env",
    )
    assert "trading_jsonl_store_bytes" not in body


def test_alert_rules_stay_parsable_and_unique() -> None:
    alerts = parse_alerts()
    text = ALERTS_FILE.read_text(encoding="utf-8")
    declared = _ALERT_RE.findall(text)
    assert len(declared) >= 20
    # Every declared alert has exactly one expression and no name is reused.
    assert sorted(alerts) == sorted(declared)
    assert len(set(declared)) == len(declared)
    for name, expr in alerts.items():
        assert expr, f"{name} has no expression"
        assert expr.count("(") == expr.count(")"), f"{name} has unbalanced parentheses"


# ---------------------------------------------------------------------------
# Inference backend mix: the cluster fallback must be observable
# ---------------------------------------------------------------------------

def inference_render(
    tmp_path: Path,
    *,
    backend: str,
    use_tabular_model: bool,
    stats: dict[str, int] | None,
    age: timedelta = timedelta(minutes=2),
) -> dict[str, float]:
    """Gauge values for one deployment profile plus its backend counters."""
    env_file = tmp_path / "deployment.env"
    env_file.write_text(
        "DRY_RUN=true\n"
        f"USE_TABULAR_MODEL={'true' if use_tabular_model else 'false'}\n"
        f"TABULAR_MODEL_BACKEND={backend}\n",
        encoding="utf-8",
    )
    stats_file = tmp_path / "backend_stats.json"
    if stats is not None:
        stamp = datetime(2026, 11, 25, 12, 0, tzinfo=UTC) - age
        stats_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "updated_utc": stamp.isoformat(),
                    "last_backend": max(stats),
                    "decisions": stats,
                }
            ),
            encoding="utf-8",
        )
    body = render_metrics(
        tmp_path / "STOP", "", tmp_path / "signal.json", tmp_path / "journal.csv",
        tmp_path / "bot.log",
        now=datetime(2026, 11, 25, 12, 0, tzinfo=UTC),
        scorecard_gate=scorecard_gate_settings(gate_env(tmp_path, None)),
        deployment_env_file=env_file,
        inference_stats_file=stats_file,
    )
    return gauge_values(body)


def test_hailo_profile_publishes_the_backend_mix(tmp_path) -> None:
    values = inference_render(
        tmp_path, backend="hailo", use_tabular_model=True,
        stats={"hailo": 8, "cpu": 2},
    )
    assert values["trading_inference_model_enabled"] == 1
    assert values["trading_inference_stats_present"] == 1
    assert values["trading_inference_expected_backend_hailo"] == 1
    assert 100 < values["trading_inference_stats_age_seconds"] < 140
    assert values['trading_inference_decisions_total{backend="hailo"}'] == 8
    assert values['trading_inference_decisions_total{backend="cpu"}'] == 2
    assert values['trading_inference_backend_share{backend="hailo"}'] == 0.8
    assert values['trading_inference_backend_share{backend="cpu"}'] == 0.2
    # No rules_only counter means no gauge, not a zero that dilutes the mix.
    assert 'trading_inference_backend_share{backend="rules_only"}' not in (
        "\n".join(values))


def test_catboost_profile_cannot_match_the_hailo_fallback_alert(tmp_path) -> None:
    """A single-node Pi legitimately runs on CPU, so it must stay silent."""
    values = inference_render(
        tmp_path, backend="catboost", use_tabular_model=True,
        stats={"cpu": 10},
    )
    assert values["trading_inference_expected_backend_hailo"] == 0
    assert values['trading_inference_backend_share{backend="cpu"}'] == 1.0


def test_rules_only_fallback_is_reported_as_a_share(tmp_path) -> None:
    values = inference_render(
        tmp_path, backend="hailo", use_tabular_model=True,
        stats={"hailo": 18, "cpu": 1, "rules_only": 1},
    )
    assert values['trading_inference_backend_share{backend="rules_only"}'] == 0.05


def test_tabular_model_disabled_publishes_no_counters_and_no_alert(tmp_path) -> None:
    """A rules-only deployment has no backend mix to monitor."""
    values = inference_render(
        tmp_path, backend="catboost", use_tabular_model=False, stats=None)
    assert values["trading_inference_model_enabled"] == 0
    assert values["trading_inference_stats_present"] == 0
    assert "trading_inference_backend_share" not in str(values)


def test_corrupt_counter_file_is_reported_as_absent(tmp_path) -> None:
    stats_file = tmp_path / "backend_stats.json"
    stats_file.write_text("{truncated", encoding="utf-8")
    env_file = tmp_path / "deployment.env"
    env_file.write_text(
        "DRY_RUN=true\nUSE_TABULAR_MODEL=true\nTABULAR_MODEL_BACKEND=hailo\n",
        encoding="utf-8",
    )
    body = render_metrics(
        tmp_path / "STOP", "", tmp_path / "signal.json", tmp_path / "journal.csv",
        tmp_path / "bot.log",
        now=datetime(2026, 11, 25, 12, 0, tzinfo=UTC),
        scorecard_gate=scorecard_gate_settings(gate_env(tmp_path, None)),
        deployment_env_file=env_file,
        inference_stats_file=stats_file,
    )
    values = gauge_values(body)
    assert values["trading_inference_stats_present"] == 0
    assert "trading_inference_stats_age_seconds" not in values


def test_inference_gauges_are_absent_without_a_stats_file(tmp_path) -> None:
    body = render_metrics(
        tmp_path / "STOP", "", tmp_path / "signal.json", tmp_path / "journal.csv",
        tmp_path / "bot.log",
        now=datetime(2026, 11, 25, 12, 0, tzinfo=UTC),
        scorecard_gate=scorecard_gate_settings(gate_env(tmp_path, None)),
        deployment_env_file=write_deployment_env(tmp_path, dry_run=True),
    )
    assert "trading_inference_" not in body


# ---------------------------------------------------------------------------
# Active model release: which paired release this host is trading on
# ---------------------------------------------------------------------------

def release_render(tmp_path: Path, release_root: str) -> dict[str, float]:
    """Gauge values for one model release root state."""
    body = render(
        tmp_path,
        {"SCORECARD_STATUS_JSON": str(tmp_path / "absent.json")},
        dry_run=True,
        model_release_root=release_root,
    )
    return gauge_values(body)


def test_promoted_release_publishes_verified_gauges(tmp_path) -> None:
    root = write_release_root(tmp_path)
    values = release_render(tmp_path, str(root))
    assert values["trading_model_release_enabled"] == 1
    assert values["trading_model_release_present"] == 1
    assert values["trading_model_release_artifacts_ok"] == 1
    assert values["trading_model_release_features"] == 2
    assert values["trading_model_release_age_seconds"] >= 0


def test_unset_release_root_cannot_match_the_missing_release_alert(tmp_path) -> None:
    """A host that never promotes releases publishes enabled 0, so it stays quiet."""
    values = release_render(tmp_path, "")
    assert values["trading_model_release_enabled"] == 0
    assert "trading_model_release_present" not in values
    assert "trading_model_release_artifacts_ok" not in values


def test_release_root_without_active_link_matches_the_missing_alert(tmp_path) -> None:
    (tmp_path / "models").mkdir()
    values = release_render(tmp_path, str(tmp_path / "models"))
    assert values["trading_model_release_enabled"] == 1
    assert values["trading_model_release_present"] == 0
    assert "trading_model_release_artifacts_ok" not in values


def test_tampered_release_artifact_matches_the_mismatch_alert(tmp_path) -> None:
    """The release is still live, so presence stays 1 while verification drops."""
    root = write_release_root(tmp_path, tamper="checksum")
    values = release_render(tmp_path, str(root))
    assert values["trading_model_release_present"] == 1
    assert values["trading_model_release_artifacts_ok"] == 0


def test_missing_release_artifact_matches_the_mismatch_alert(tmp_path) -> None:
    root = write_release_root(tmp_path, tamper="missing")
    values = release_render(tmp_path, str(root))
    assert values["trading_model_release_present"] == 1
    assert values["trading_model_release_artifacts_ok"] == 0


# ---------------------------------------------------------------------------
# Cluster-wide shared safety store: the thing that authorises an order
# ---------------------------------------------------------------------------

def shared_render(tmp_path: Path, marker: Path | None) -> dict[str, float]:
    """Gauge values for a cluster deployment with one shared-safety marker."""
    body = render_metrics(
        tmp_path / "STOP", "", tmp_path / "signal.json", tmp_path / "journal.csv",
        tmp_path / "bot.log",
        now=NOW,
        scorecard_gate=scorecard_gate_settings(gate_env(tmp_path, None)),
        deployment_env_file=write_deployment_env(tmp_path, dry_run=True),
        shared_safety_health_file=str(marker) if marker is not None else "",
    )
    return gauge_values(body)


def test_shared_store_publishes_the_full_status(tmp_path) -> None:
    values = shared_render(tmp_path, write_shared_marker(tmp_path))
    assert values["trading_shared_safety_enabled"] == 1
    assert values["trading_shared_safety_status_present"] == 1
    assert values["trading_shared_safety_store_up"] == 1
    assert values["trading_shared_safety_state_present"] == 1
    assert values["trading_shared_safety_state_fresh"] == 1
    assert values["trading_shared_safety_kill_switch_active"] == 0
    assert values["trading_shared_safety_pending_order"] == 0
    assert 100 < values["trading_shared_safety_status_age_seconds"] < 140


def test_single_node_profile_cannot_match_the_shared_alerts(tmp_path) -> None:
    """A Pi without shared safety publishes enabled 0 and stays silent."""
    env_file = tmp_path / "deployment.env"
    env_file.write_text("DRY_RUN=true\n", encoding="utf-8")
    body = render_metrics(
        tmp_path / "STOP", "", tmp_path / "signal.json", tmp_path / "journal.csv",
        tmp_path / "bot.log",
        now=NOW,
        scorecard_gate=scorecard_gate_settings(gate_env(tmp_path, None)),
        deployment_env_file=env_file,
        shared_safety_health_file=str(tmp_path / "absent.env"),
    )
    values = gauge_values(body)
    assert values["trading_shared_safety_enabled"] == 0
    # No availability claim is published for a store this host does not use.
    assert "trading_shared_safety_status_present" not in values
    assert "trading_shared_safety_store_up" not in values


def test_missing_shared_marker_matches_the_unavailable_alert(tmp_path) -> None:
    """The deployment asks for a shared store but the bot published nothing."""
    values = shared_render(tmp_path, tmp_path / "absent.env")
    assert values["trading_shared_safety_enabled"] == 1
    assert values["trading_shared_safety_status_present"] == 0
    assert "trading_shared_safety_store_up" not in values


def test_unreadable_shared_marker_is_reported_as_absent(tmp_path) -> None:
    marker = tmp_path / "shared_safety.env"
    marker.write_text("schema_version=1\nenabled=1\nstore_up=not-a-number\n",
                      encoding="utf-8")
    values = shared_render(tmp_path, marker)
    assert values["trading_shared_safety_enabled"] == 1
    assert values["trading_shared_safety_status_present"] == 0


def test_store_outage_matches_the_unavailable_alert(tmp_path) -> None:
    values = shared_render(
        tmp_path,
        write_shared_marker(
            tmp_path, store_up=False, state_present=False, state_fresh=False
        ),
    )
    assert values["trading_shared_safety_store_up"] == 0
    assert values["trading_shared_safety_state_present"] == 0
    assert values["trading_shared_safety_state_fresh"] == 0


def test_stale_shared_status_matches_both_alerts(tmp_path) -> None:
    """A healthy marker that stopped being refreshed is still a finding."""
    values = shared_render(
        tmp_path,
        write_shared_marker(tmp_path, age=timedelta(minutes=20), state_fresh=False),
    )
    assert values["trading_shared_safety_status_age_seconds"] > 300
    assert values["trading_shared_safety_state_fresh"] == 0


def test_absent_shared_state_row_matches_the_unknown_state_alert(tmp_path) -> None:
    """The store answered, only the scope has no row: seeding, not an outage."""
    values = shared_render(
        tmp_path,
        write_shared_marker(tmp_path, state_present=False, state_fresh=False),
    )
    assert values["trading_shared_safety_store_up"] == 1
    assert values["trading_shared_safety_state_present"] == 0


def test_shared_kill_switch_matches_its_own_alert(tmp_path) -> None:
    values = shared_render(tmp_path, write_shared_marker(tmp_path, kill_switch=True))
    assert values["trading_shared_safety_kill_switch_active"] == 1


def test_unresolved_shared_reservation_matches_its_alert(tmp_path) -> None:
    values = shared_render(tmp_path, write_shared_marker(tmp_path, pending=True))
    assert values["trading_shared_safety_pending_order"] == 1
