"""Tests for the read-only market recorder watch.

The watch is the only signal that the single data source behind the dated
training snapshots is still recording, so the tests concentrate on the two
properties that matter: the probe must stay read-only and bounded, and every
missing or unreadable input must become a finding instead of a clean report.
"""

from __future__ import annotations

import ast
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts import check_recorder_health as cli
from src import recorder_watch as watch
from src.task_status import read_task_status

REPO = Path(__file__).resolve().parents[1]
NOW = datetime(2027, 1, 17, 12, 0, 0, tzinfo=UTC)

ENV_KEYS = (
    watch.SSH_TARGET_ENV,
    watch.DATA_DIR_ENV,
    watch.REPORT_PATH_ENV,
    watch.NOTIFY_ENV,
)


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """An operator workstation may already export these; tests must not inherit them."""
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def recorder_default_symbols() -> tuple[str, ...]:
    """``DEFAULT_SYMBOLS`` from the recorder module, without importing ``ccxt``."""
    tree = ast.parse(
        (REPO / "src" / "public_market_recorder.py").read_text(encoding="utf-8")
    )
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == "DEFAULT_SYMBOLS":
                return tuple(ast.literal_eval(node.value))
    raise AssertionError("DEFAULT_SYMBOLS not found in src/public_market_recorder.py")


class FakeCompleted:
    def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def healthy_payload(now: datetime = NOW) -> dict[str, str]:
    """Probe payload of a fully healthy recorder at ``now``."""
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    values = {
        "probe_utc": stamp,
        "data_dir_present": "1",
        "status_marker": "1",
        "rec_exit_code": "0",
        "rec_finished_unixtime": str(int((now - timedelta(minutes=2)).timestamp())),
        "rec_candle_rows": "8640",
        "rec_ticker_rows": "1",
        "candle_file_present": "1",
        "candle_file_bytes": "21688391",
        "candle_last_utc": stamp,
        "candle_rows_today": "8640",
        "candle_rows_yesterday": "8640",
        "ticker_file_present": "1",
        "ticker_file_bytes": "173177337",
        "ticker_last_utc": stamp,
        "disk_free_bytes": str(912 * 1024**3),
        "disk_total_bytes": str(1024 * 1024**3),
        "probe_done": "1",
    }
    for symbol in watch.DEFAULT_SYMBOLS:
        values[f"candle_last[{symbol}]"] = stamp
    return values


def payload_text(values: dict[str, str]) -> str:
    return "\n".join(f"{key}={value}" for key, value in values.items()) + "\n"


def codes(findings: tuple[watch.Finding, ...] | list[watch.Finding]) -> set[str]:
    return {finding.code for finding in findings}


def evaluate(values: dict[str, str], **kwargs: object) -> tuple[watch.Finding, ...]:
    probe = watch.ProbeResult(ok=True, values=values)
    kwargs.setdefault("now", NOW)
    kwargs.setdefault("min_rows", 1)
    return watch.evaluate_probe(probe, **kwargs)  # type: ignore[arg-type]


def write_recorder_dir(directory: Path, last_write: datetime) -> None:
    """A recorder data directory whose newest row is at ``last_write``."""
    directory.mkdir(parents=True, exist_ok=True)
    rows = ["timestamp_utc,symbol,open,high,low,close,volume"]
    tickers = ["observed_at_utc,exchange_timestamp_utc,symbol,bid,ask,last"]
    for day in (last_write - timedelta(days=1), last_write):
        for minute in range(0, 60, 10):
            stamp = day.replace(hour=11, minute=minute).strftime("%Y-%m-%dT%H:%M:%SZ")
            for symbol in watch.DEFAULT_SYMBOLS:
                rows.append(f"{stamp},{symbol},1,1,1,1,1")
                tickers.append(f"{stamp},{stamp},{symbol},1,1,1")
    (directory / watch.CANDLE_FILE).write_text("\n".join(rows) + "\n", encoding="utf-8")
    (directory / watch.TICKER_FILE).write_text("\n".join(tickers) + "\n", encoding="utf-8")
    marker = [
        "exit_code=0",
        f"finished_unixtime={last_write.timestamp()}",
        "ticker_rows=1",
        "candle_rows=60",
    ]
    (directory / watch.STATUS_MARKER_FILE).write_text(
        "\n".join(marker) + "\n", encoding="utf-8"
    )


def test_default_symbols_match_the_recorder() -> None:
    """The copied contract may never drift from the recorder it watches."""
    assert watch.DEFAULT_SYMBOLS == recorder_default_symbols()


def test_probe_payload_is_read_only_and_bounded() -> None:
    script = watch.build_probe_script(
        "/mnt/nvme_data/trading-market-recorder/data",
        today="2027-01-17",
        yesterday="2027-01-16",
    )
    assert "tail -c" in script and "tail -n" in script
    # No shell output redirection at all, except discarding df's stderr.
    assert " > " not in script and ">>" not in script
    for forbidden in ("rm ", "mv ", "cp ", "tee ", "dd ", "touch ", "mkdir ",
                      "systemctl"):
        assert forbidden not in script
    assert "/mnt/nvme_data/trading-market-recorder/data" in script


def test_probe_dates_are_supplied_by_the_caller() -> None:
    script = watch.build_probe_script(
        "/data", today="2027-01-17", yesterday="2027-01-16"
    )
    assert "-v t='2027-01-17'" in script and "-v y='2027-01-16'" in script
    assert "date -d" not in script


def test_probe_dates_cannot_be_read_as_arithmetic() -> None:
    """An unquoted ``-v t=2027-01-17`` is ``2009`` to awk, so counts would be 0."""
    assert watch.awk_date("2027-01-17") == "'2027-01-17'"
    with pytest.raises(ValueError):
        watch.awk_date("2027-01")
    with pytest.raises(ValueError):
        watch.awk_date("2027-01-17'; rm -rf /")


def test_probe_payload_quotes_the_data_directory() -> None:
    script = watch.build_probe_script(
        "/data; rm -rf /", today="2027-01-17", yesterday="2027-01-16"
    )
    assert "'/data; rm -rf /'" in script


def test_parse_probe_output_ignores_malformed_lines() -> None:
    values = watch.parse_probe_output(
        "probe_done=1\nnot a pair\n  candle_rows_today=8640\n\n"
    )
    assert values == {"probe_done": "1", "candle_rows_today": "8640"}


def test_healthy_recorder_reports_no_findings() -> None:
    assert evaluate(healthy_payload()) == ()


def test_missing_data_dir_is_a_single_finding() -> None:
    values = healthy_payload()
    values["data_dir_present"] = "0"
    assert codes(evaluate(values)) == {"data_dir_missing"}


def test_absent_status_marker_fails_closed() -> None:
    values = healthy_payload()
    values.pop("status_marker")
    assert codes(evaluate(values)) == {"status_marker_missing"}


def test_unparseable_status_marker_fails_closed() -> None:
    values = healthy_payload()
    values["rec_finished_unixtime"] = "not-a-number"
    assert codes(evaluate(values)) == {"status_marker_unparseable"}


def test_stale_status_marker_is_reported() -> None:
    values = healthy_payload()
    values["rec_finished_unixtime"] = str(
        int((NOW - timedelta(hours=6)).timestamp())
    )
    assert "status_marker_stale" in codes(evaluate(values))


def test_nonzero_recorder_exit_code_is_reported() -> None:
    values = healthy_payload()
    values["rec_exit_code"] = "1"
    assert "status_marker_exit_nonzero" in codes(evaluate(values))


def test_missing_candle_file_fails_closed() -> None:
    values = healthy_payload()
    values["candle_file_present"] = "0"
    assert codes(evaluate(values)) == {"candle_file_missing"}


def test_stale_candles_are_reported() -> None:
    values = healthy_payload()
    old = (NOW - timedelta(hours=9)).strftime("%Y-%m-%dT%H:%M:%SZ")
    values["candle_last_utc"] = old
    for symbol in watch.DEFAULT_SYMBOLS:
        values[f"candle_last[{symbol}]"] = old
    found = codes(evaluate(values))
    assert "candle_stale" in found and "symbol_candle_stale" in found


def test_unusable_candle_timestamp_is_reported() -> None:
    values = healthy_payload()
    values["candle_last_utc"] = "yesterday"
    assert "candle_last_unparseable" in codes(evaluate(values))


def test_market_without_candles_is_named() -> None:
    values = healthy_payload()
    values.pop("candle_last[SUI/EUR]")
    findings = evaluate(values)
    assert "symbol_not_recording" in codes(findings)
    message = next(
        finding.message for finding in findings
        if finding.code == "symbol_not_recording"
    )
    assert "SUI/EUR" in message


def test_recorder_down_for_a_full_day_is_reported() -> None:
    values = healthy_payload()
    values["candle_rows_yesterday"] = "0"
    assert codes(evaluate(values)) == {"coverage_missing_yesterday"}


def test_partial_day_below_the_floor_is_reported() -> None:
    values = healthy_payload()
    values["candle_rows_yesterday"] = "4000"
    # The default floor is 90% of symbols x 1440, i.e. 7776 rows for six markets.
    assert codes(evaluate(values, min_rows=None)) == {"coverage_low_yesterday"}
    assert codes(evaluate(values, min_rows=3000)) == set()


def test_missing_today_rows_are_reported() -> None:
    values = healthy_payload()
    values["candle_rows_today"] = "0"
    assert codes(evaluate(values)) == {"coverage_missing_today"}


def test_coverage_floor_scales_with_the_market_count() -> None:
    assert watch.expected_rows_per_day(watch.DEFAULT_SYMBOLS) == 8640
    assert watch.coverage_floor(watch.DEFAULT_SYMBOLS) == 7776


def test_missing_per_day_counts_fail_closed() -> None:
    values = healthy_payload()
    values.pop("candle_rows_yesterday")
    assert codes(evaluate(values)) == {"coverage_unavailable"}


def test_unknown_disk_headroom_fails_closed() -> None:
    values = healthy_payload()
    values.pop("disk_free_bytes")
    assert codes(evaluate(values)) == {"disk_unknown"}


def test_low_disk_headroom_is_reported() -> None:
    values = healthy_payload()
    values["disk_free_bytes"] = str(1024**3)
    assert codes(evaluate(values)) == {"disk_free_low"}


def test_run_probe_fails_closed_on_transport_error() -> None:
    def boom(*args: object, **kwargs: object) -> FakeCompleted:
        raise OSError("ssh: connect to host: no route to host")

    probe = watch.run_probe("/data", ssh_target="trading@recorder", run=boom)
    assert not probe.ok and "could not run" in probe.error


def test_run_probe_fails_closed_on_nonzero_exit() -> None:
    def failing(*args: object, **kwargs: object) -> FakeCompleted:
        return FakeCompleted(255, "", "ssh: permission denied")

    probe = watch.run_probe("/data", ssh_target="trading@recorder", run=failing)
    assert not probe.ok and "permission denied" in probe.error


def test_run_probe_fails_closed_on_truncated_output() -> None:
    def partial(*args: object, **kwargs: object) -> FakeCompleted:
        return FakeCompleted(0, "probe_utc=2027-01-17T12:00:00Z\n")

    probe = watch.run_probe("/data", run=partial)
    assert not probe.ok and "ended before completion" in probe.error


def test_ssh_probe_uses_batch_mode_and_stdin_payload() -> None:
    argv = watch.ssh_argv("trading@recorder.local")
    assert argv[0] == "ssh" and "BatchMode=yes" in argv
    assert argv[-2:] == ["trading@recorder.local", "sh -s"]


def test_resolve_ssh_target_accepts_the_trading_account_only() -> None:
    assert watch.resolve_ssh_target("") == ""
    assert watch.resolve_ssh_target("recorder.local") == "trading@recorder.local"
    assert (
        watch.resolve_ssh_target("trading@recorder.local")
        == "trading@recorder.local"
    )


@pytest.mark.parametrize("rejected", ["root@recorder.local", "trading@"])
def test_resolve_ssh_target_rejects_other_accounts(rejected: str) -> None:
    with pytest.raises(ValueError):
        watch.resolve_ssh_target(rejected)


def test_resolve_ssh_target_falls_back_to_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(watch.SSH_TARGET_ENV, "recorder.local")
    assert watch.resolve_ssh_target(None) == "trading@recorder.local"
    # An explicit empty target means "read locally" and must win over the env.
    assert watch.resolve_ssh_target("") == ""
    monkeypatch.setenv(watch.SSH_TARGET_ENV, "root@recorder.local")
    with pytest.raises(ValueError):
        watch.resolve_ssh_target(None)


def test_watch_recorder_probe_failure_exits_two() -> None:
    def boom(*args: object, **kwargs: object) -> FakeCompleted:
        raise OSError("no ssh binary")

    result = watch.watch_recorder(
        data_dir="/data", ssh_target="recorder.local", run=boom
    )
    assert result.source == "ssh"
    assert result.status == "probe_failed"
    assert result.exit_code == watch.EXIT_PROBE_FAILED


def test_watch_recorder_healthy_local_run(tmp_path: Path) -> None:
    write_recorder_dir(tmp_path, NOW)
    result = watch.watch_recorder(
        data_dir=str(tmp_path), now=NOW, min_rows=1, run=subprocess.run
    )
    assert result.source == "local"
    assert result.findings == ()
    assert result.exit_code == watch.EXIT_CLEAN
    assert result.values["symbols_expected"] == str(len(watch.DEFAULT_SYMBOLS))
    assert result.values["symbols_recent"] == str(len(watch.DEFAULT_SYMBOLS))


def test_watch_recorder_finds_a_dead_recorder(tmp_path: Path) -> None:
    write_recorder_dir(tmp_path, NOW - timedelta(days=2))
    result = watch.watch_recorder(
        data_dir=str(tmp_path), now=NOW, min_rows=1, run=subprocess.run
    )
    assert result.exit_code == watch.EXIT_FINDINGS
    assert "status_marker_stale" in codes(result.findings)
    assert "candle_stale" in codes(result.findings)


def test_local_probe_reads_a_real_recorder_directory(tmp_path: Path) -> None:
    write_recorder_dir(tmp_path, NOW)
    probe = watch.run_probe(str(tmp_path), now=NOW, run=subprocess.run)
    assert probe.ok, probe.error
    assert probe.values["data_dir_present"] == "1"
    assert probe.values["status_marker"] == "1"
    assert probe.values["rec_exit_code"] == "0"
    newest = NOW.replace(hour=11, minute=50).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert probe.values["candle_last_utc"] == newest
    assert int(probe.values["disk_free_bytes"]) > 0
    per_market = [
        key for key in probe.values if key.startswith("candle_last[")
    ]
    assert len(per_market) == len(watch.DEFAULT_SYMBOLS)


def test_local_probe_reports_a_missing_directory(tmp_path: Path) -> None:
    probe = watch.run_probe(
        str(tmp_path / "absent"), now=NOW, run=subprocess.run
    )
    assert probe.ok and probe.values["data_dir_present"] == "0"
    findings = watch.evaluate_probe(probe, now=NOW)
    assert codes(findings) == {"data_dir_missing"}


def test_derived_values_count_only_stale_markets() -> None:
    values = healthy_payload()
    stale = (NOW - timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    values["candle_last[SUI/EUR]"] = stale
    derived = watch._derived_values(
        watch.ProbeResult(ok=True, values=values), watch.DEFAULT_SYMBOLS, NOW
    )
    assert derived["symbols_recent"] == str(len(watch.DEFAULT_SYMBOLS))
    assert derived["symbols_stale"] == "SUI/EUR"


def test_report_marker_is_readable_by_the_task_status_reader(
    tmp_path: Path,
) -> None:
    result = watch.WatchResult(
        source="ssh",
        data_dir="/data",
        ssh_target="trading@recorder.local",
        values=healthy_payload(),
        findings=(watch.Finding("candle_stale", "newest candle is old"),),
        started=NOW,
        finished=NOW + timedelta(seconds=3),
    )
    report = tmp_path / "results" / "recorder_watch" / "latest_status.env"
    assert watch.write_report_marker(result, str(report)) is True
    status = read_task_status(report)
    assert status is not None
    assert status["schema_version"] == str(watch.WATCH_SCHEMA_VERSION)
    assert status["status"] == "finding"
    assert status["exit_code"] == str(watch.EXIT_FINDINGS)
    assert status["codes"] == "candle_stale"
    assert status["ssh_target"] == "trading@recorder.local"
    assert int(status["finished_unixtime"]) > int(status["started_unixtime"])


def test_probe_failed_marker_keeps_the_reason_label_safe() -> None:
    result = watch.WatchResult(
        source="ssh",
        data_dir="/data",
        ssh_target="trading@recorder.local",
        probe_error="ssh: permission denied",
        started=NOW,
        finished=NOW,
    )
    values = watch.marker_values(result)
    assert values["status"] == "probe_failed"
    assert values["exit_code"] == watch.EXIT_PROBE_FAILED
    reason = str(values["reason"])
    assert " " not in reason and ";" not in reason


def test_clean_pass_marker_reason_is_not_probe_failed() -> None:
    """A healthy recorder must not be reported as a transport failure.

    ``reason`` used to fall back to ``probe_failed`` whenever there were no
    finding codes, so a clean pass published ``status=ok`` next to
    ``reason=probe_failed``.
    """
    result = watch.WatchResult(
        source="local",
        data_dir="/data",
        ssh_target="",
        values=healthy_payload(),
        started=NOW,
        finished=NOW,
    )
    values = watch.marker_values(result)
    assert values["status"] == "ok"
    assert values["exit_code"] == watch.EXIT_CLEAN
    assert values["findings"] == 0
    assert values["codes"] == ""
    assert values["reason"] == "ok"


def test_notification_text_names_the_problem() -> None:
    result = watch.WatchResult(
        source="ssh",
        data_dir="/data",
        ssh_target="trading@recorder.local",
        findings=(watch.Finding("coverage_missing_yesterday", "down a full day"),),
    )
    title, body = watch.notification_text(result)
    assert title == "Market recorder watch"
    assert "coverage_missing_yesterday" in body


class RecordingRun:
    """Fake ``subprocess.run`` returning one canned probe payload."""

    def __init__(self, payload: dict[str, str]) -> None:
        self.payload = payload
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs: object) -> FakeCompleted:
        self.calls.append(list(argv))
        return FakeCompleted(0, payload_text(self.payload))

    def notify_argv(self) -> list[str] | None:
        for argv in self.calls:
            if argv[0].endswith("notify-send"):
                return argv
        return None


def test_notification_is_skipped_when_notify_send_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(watch.shutil, "which", lambda name: None)
    values = healthy_payload()
    values["candle_rows_yesterday"] = "0"
    runner = RecordingRun(values)
    result = watch.watch_recorder(
        data_dir="/data", ssh_target="recorder.local", notify=True,
        now=NOW, min_rows=1, run=runner,
    )
    assert result.exit_code == watch.EXIT_FINDINGS
    assert result.notified is False
    assert runner.notify_argv() is None


def test_notification_is_sent_for_a_problem(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(watch.shutil, "which", lambda name: "/usr/bin/notify-send")
    values = healthy_payload()
    values["candle_rows_yesterday"] = "0"
    runner = RecordingRun(values)
    result = watch.watch_recorder(
        data_dir="/data", notify=True, now=NOW, min_rows=1, run=runner,
    )
    assert result.notified is True
    argv = runner.notify_argv()
    assert argv is not None and argv[0] == "/usr/bin/notify-send"
    assert "coverage_missing_yesterday" in argv[-1]


def test_healthy_run_never_notifies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(watch.shutil, "which", lambda name: "/usr/bin/notify-send")
    runner = RecordingRun(healthy_payload())
    result = watch.watch_recorder(
        data_dir="/data", notify=True, now=NOW, min_rows=1, run=runner,
    )
    assert result.notified is False
    assert runner.notify_argv() is None


def test_cli_json_reports_a_healthy_recorder(tmp_path: Path) -> None:
    # The CLI probes the real clock, so this fixture is stamped against it.
    write_recorder_dir(tmp_path, datetime.now(UTC))
    report = tmp_path / "marker.env"
    exit_code = cli.main(
        [
            "--data-dir", str(tmp_path),
            "--min-rows-per-day", "1",
            "--max-candle-age-seconds", "86400",
            "--report-file", str(report),
            "--json",
        ]
    )
    assert exit_code == watch.EXIT_CLEAN
    status = read_task_status(report)
    assert status is not None and status["status"] == "ok"


def test_cli_reports_findings_and_writes_the_marker(tmp_path: Path) -> None:
    write_recorder_dir(tmp_path, datetime.now(UTC) - timedelta(days=3))
    report = tmp_path / "marker.env"
    exit_code = cli.main(
        [
            "--data-dir", str(tmp_path),
            "--min-rows-per-day", "1",
            "--report-file", str(report),
        ]
    )
    assert exit_code == watch.EXIT_FINDINGS
    status = read_task_status(report)
    assert status is not None and status["status"] == "finding"


def test_cli_refuses_a_non_trading_ssh_target(capsys) -> None:
    exit_code = cli.main(
        ["--ssh-target", "root@recorder.local", "--no-report", "--json"]
    )
    assert exit_code == watch.EXIT_PROBE_FAILED
    assert "refusing to probe" in capsys.readouterr().err


def test_cli_environment_supplies_the_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(watch.SSH_TARGET_ENV, "root@recorder.local")
    assert cli.main(["--no-report", "--json"]) == watch.EXIT_PROBE_FAILED


def test_cli_notify_switch_follows_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(watch.NOTIFY_ENV, raising=False)
    assert cli.should_notify(cli.build_parser().parse_args([])) is False
    monkeypatch.setenv(watch.NOTIFY_ENV, "1")
    assert cli.should_notify(cli.build_parser().parse_args([])) is True
    args = cli.build_parser().parse_args(["--no-notify"])
    assert cli.should_notify(args) is False


def test_cli_data_dir_and_report_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(watch.DATA_DIR_ENV, raising=False)
    monkeypatch.delenv(watch.REPORT_PATH_ENV, raising=False)
    assert watch.resolve_data_dir(None) == watch.DEFAULT_DATA_DIR
    assert watch.resolve_data_dir(" /other ") == "/other"
    monkeypatch.setenv(watch.DATA_DIR_ENV, "/from/env")
    assert watch.resolve_data_dir(None) == "/from/env"
    assert watch.resolve_report_path(None) == watch.DEFAULT_REPORT_PATH
    assert cli.report_path_for(cli.build_parser().parse_args(["--no-report"])) == ""
