"""Tests for the read-only research signal watch.

The watch is the only signal that the external-influence input the bot and the
news veto consume is usable, so the tests concentrate on the two properties that
matter: the probe must stay read-only and bounded, and every missing, stale or
malformed input must become a finding instead of a clean report.
"""

from __future__ import annotations

import ast
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts import check_research_signal_health as cli
from src import research_watch as watch
from src.task_status import read_task_status

REPO = Path(__file__).resolve().parents[1]
NOW = datetime(2027, 1, 17, 12, 0, 0, tzinfo=UTC)

ENV_KEYS = (
    watch.SSH_TARGET_ENV,
    watch.SIGNAL_PATH_ENV,
    watch.NEWS_STORE_PATH_ENV,
    watch.REPORT_PATH_ENV,
    watch.NOTIFY_ENV,
)


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """An operator workstation may already export these; tests must not inherit them."""
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def store_default_from_news_item_store() -> str:
    """``DEFAULT_NEWS_ITEM_STORE_PATH`` without importing the store module."""
    tree = ast.parse((REPO / "src" / "news_item_store.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == (
                "DEFAULT_NEWS_ITEM_STORE_PATH"
            ):
                return str(ast.literal_eval(node.value))
    raise AssertionError(
        "DEFAULT_NEWS_ITEM_STORE_PATH not found in src/news_item_store.py"
    )


class FakeCompleted:
    def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def healthy_payload(now: datetime = NOW) -> dict[str, str]:
    """Probe payload of a fully healthy research signal at ``now``."""
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "probe_utc": stamp,
        "signal_present": "1",
        "signal_bytes": "41873",
        "signal_mtime_unixtime": str(int((now - timedelta(minutes=6)).timestamp())),
        "signal_timestamp_utc": (now - timedelta(minutes=6)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        ),
        "signal_sentiment_score": "0.31",
        "signal_confidence": "0.62",
        "signal_risk_score": "0.24",
        "signal_market_regime": "bull",
        "news_store_present": "1",
        "news_store_bytes": "90211",
        "news_store_records": "412",
        "news_store_newest_fetched_at": (now - timedelta(minutes=6)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        ),
        "disk_free_bytes": str(912 * 1024**3),
        "disk_total_bytes": str(1024 * 1024**3),
        "probe_done": "1",
    }


def payload_text(values: dict[str, str]) -> str:
    return "\n".join(f"{key}={value}" for key, value in values.items()) + "\n"


def codes(findings: tuple[watch.Finding, ...] | list[watch.Finding]) -> set[str]:
    return {finding.code for finding in findings}


def evaluate(values: dict[str, str], **kwargs: object) -> tuple[watch.Finding, ...]:
    probe = watch.ProbeResult(ok=True, values=values)
    kwargs.setdefault("now", NOW)
    return watch.evaluate_probe(probe, **kwargs)  # type: ignore[arg-type]


def write_research_files(
    directory: Path, signal_at: datetime, store_at: datetime
) -> tuple[str, str]:
    """A checkout's signal file and news store with the documented key order."""
    directory.mkdir(parents=True, exist_ok=True)
    signal_path = directory / "research_signal_latest.json"
    store_path = directory / "research_news_items.jsonl"
    payload = {
        "timestamp_utc": signal_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sentiment_score": 0.31,
        "confidence": 0.62,
        "risk_score": 0.24,
        "market_regime": "bull",
        "citations": ["https://api.alternative.me/fng/?limit=1"],
        "news_items": [
            {
                "title": "Record high for spot ETF inflows",
                "published_at": (signal_at - timedelta(hours=2)).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                "fetched_at": signal_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "sentiment_score": 0.4,
            }
        ],
        "source_details": {
            "providers": ["fng", "news"],
            "provider_weights": {"fng": 1.0, "news": 0.6},
        },
        "integration": {
            "source": "fetch_research_signal",
            "written_at_utc": signal_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    }
    signal_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    rows = []
    for offset in (2, 1):
        stamp = (store_at - timedelta(hours=offset)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows.append(
            json.dumps(
                {
                    "schema_version": 1,
                    "record_id": f"rec-{offset}",
                    "content_sha256": f"{offset:064x}",
                    "provider": "coindesk",
                    "title": f"Headline {offset}",
                    "link": f"https://example.test/{offset}",
                    "published_at": stamp,
                    "fetched_at": stamp,
                    "stored_at": stamp,
                },
                sort_keys=True,
            )
        )
    store_path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return str(signal_path), str(store_path)


def test_default_news_store_path_matches_the_store_module() -> None:
    """The copied contract may never drift from the store the fetcher appends to."""
    assert watch.DEFAULT_NEWS_STORE_PATH == store_default_from_news_item_store()


def test_probe_payload_is_read_only_and_bounded() -> None:
    script = watch.build_probe_script(
        "/opt/trading_2/data/research_signal_latest.json",
        "/opt/trading_2/data/research_news_items.jsonl",
    )
    assert "head -c" in script and "tail -n" in script
    # No shell output redirection at all, except discarding df's stderr.
    assert " > " not in script and ">>" not in script
    for forbidden in (
        "rm ",
        "mv ",
        "cp ",
        "tee ",
        "dd ",
        "touch ",
        "mkdir ",
        "curl ",
        "wget ",
        "systemctl",
    ):
        assert forbidden not in script
    assert "/opt/trading_2/data/research_signal_latest.json" in script


def test_probe_reads_the_documented_top_level_keys() -> None:
    """The payload keys are unprefixed; only the emitted marker keys are not."""
    script = watch.build_probe_script("/data/signal.json", "/data/news.jsonl")
    for json_key in (
        '"timestamp_utc"',
        '"sentiment_score"',
        '"confidence"',
        '"risk_score"',
        '"market_regime"',
    ):
        assert json_key in script
    for out_key in (
        "signal_timestamp_utc=",
        "signal_sentiment_score=",
        "signal_confidence=",
        "signal_risk_score=",
        "signal_market_regime=",
    ):
        assert out_key in script
    assert '"signal_timestamp_utc"' not in script


def test_probe_bounds_scale_with_the_caller() -> None:
    script = watch.build_probe_script(
        "/data/signal.json", "/data/news.jsonl", read_bytes=2048, tail_lines=3
    )
    assert "head -c 2048" in script
    assert "tail -n 3" in script
    assert f"head -c {watch.PROBE_READ_BYTES}" not in script


def test_probe_payload_quotes_the_paths() -> None:
    script = watch.build_probe_script("/data; rm -rf /", "/data/a b.jsonl")
    assert "'/data; rm -rf /'" in script
    assert "'/data/a b.jsonl'" in script


def test_parse_probe_output_ignores_malformed_lines() -> None:
    values = watch.parse_probe_output(
        "probe_done=1\nnot a pair\n  signal_confidence=0.62\n\n"
    )
    assert values == {"probe_done": "1", "signal_confidence": "0.62"}


def test_healthy_signal_reports_no_findings() -> None:
    assert evaluate(healthy_payload()) == ()


def test_missing_signal_is_a_single_finding() -> None:
    values = healthy_payload()
    values["signal_present"] = "0"
    assert codes(evaluate(values)) == {"signal_missing"}


def test_unparseable_signal_timestamp_fails_closed() -> None:
    values = healthy_payload()
    values["signal_timestamp_utc"] = "yesterday"
    assert codes(evaluate(values)) == {"signal_timestamp_unparseable"}


def test_future_signal_timestamp_is_reported() -> None:
    values = healthy_payload()
    values["signal_timestamp_utc"] = (NOW + timedelta(hours=4)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    assert codes(evaluate(values)) == {"signal_timestamp_in_future"}


def test_stale_signal_is_reported() -> None:
    values = healthy_payload()
    values["signal_timestamp_utc"] = (NOW - timedelta(hours=9)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    assert codes(evaluate(values)) == {"signal_stale"}


def test_signal_age_bound_matches_the_bot_trust_window() -> None:
    """One missed hourly fetch is fine; the bound is the bot's own staleness bound."""
    assert watch.MAX_SIGNAL_AGE_SECONDS == 3 * 3600.0
    values = healthy_payload()
    values["signal_timestamp_utc"] = (NOW - timedelta(hours=2)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    assert evaluate(values) == ()


def test_non_numeric_signal_fields_fail_closed() -> None:
    values = healthy_payload()
    values["signal_sentiment_score"] = "null"
    values.pop("signal_confidence")
    assert codes(evaluate(values)) == {
        "signal_sentiment_score_unusable",
        "signal_confidence_unusable",
    }


def test_unknown_market_regime_is_reported() -> None:
    values = healthy_payload()
    values["signal_market_regime"] = "sidewayss"
    assert codes(evaluate(values)) == {"signal_market_regime_unusable"}


@pytest.mark.parametrize("regime", watch.VALID_MARKET_REGIMES)
def test_every_documented_regime_is_accepted(regime: str) -> None:
    values = healthy_payload()
    values["signal_market_regime"] = regime
    assert evaluate(values) == ()


def test_missing_news_store_is_a_single_finding() -> None:
    values = healthy_payload()
    values["news_store_present"] = "0"
    assert codes(evaluate(values)) == {"news_store_missing"}


def test_empty_news_store_is_reported() -> None:
    values = healthy_payload()
    values["news_store_records"] = "0"
    assert codes(evaluate(values)) == {"news_store_empty"}


def test_unreadable_news_store_fails_closed() -> None:
    values = healthy_payload()
    values["news_store_records"] = "not-a-number"
    assert codes(evaluate(values)) == {"news_store_unreadable"}


def test_news_store_without_usable_fetched_at_fails_closed() -> None:
    values = healthy_payload()
    values["news_store_newest_fetched_at"] = ""
    assert codes(evaluate(values)) == {"news_store_newest_unparseable"}


def test_stale_news_store_is_reported() -> None:
    values = healthy_payload()
    values["news_store_newest_fetched_at"] = (NOW - timedelta(days=3)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    assert codes(evaluate(values)) == {"news_store_stale"}


def test_minimum_record_threshold_is_configurable() -> None:
    values = healthy_payload()
    values["news_store_records"] = "4"
    assert evaluate(values) == ()
    assert codes(evaluate(values, min_records=10)) == {"news_store_empty"}


def test_unknown_disk_headroom_fails_closed() -> None:
    values = healthy_payload()
    values.pop("disk_free_bytes")
    assert codes(evaluate(values)) == {"disk_unknown"}


def test_low_disk_headroom_is_reported() -> None:
    values = healthy_payload()
    values["disk_free_bytes"] = str(1024**2)
    assert codes(evaluate(values)) == {"disk_free_low"}


def test_run_probe_fails_closed_on_transport_error() -> None:
    def boom(*args: object, **kwargs: object) -> FakeCompleted:
        raise OSError("ssh: connect to host: no route to host")

    probe = watch.run_probe("/data/signal.json", "/data/news.jsonl",
                            ssh_target="trading@node", run=boom)
    assert not probe.ok and "could not run" in probe.error


def test_run_probe_fails_closed_on_nonzero_exit() -> None:
    def failing(*args: object, **kwargs: object) -> FakeCompleted:
        return FakeCompleted(255, "", "ssh: permission denied")

    probe = watch.run_probe("/data/signal.json", "/data/news.jsonl",
                            ssh_target="trading@node", run=failing)
    assert not probe.ok and "permission denied" in probe.error


def test_run_probe_fails_closed_on_truncated_output() -> None:
    def partial(*args: object, **kwargs: object) -> FakeCompleted:
        return FakeCompleted(0, "probe_utc=2027-01-17T12:00:00Z\n")

    probe = watch.run_probe("/data/signal.json", "/data/news.jsonl", run=partial)
    assert not probe.ok and "ended before completion" in probe.error


def test_ssh_probe_uses_batch_mode_and_stdin_payload() -> None:
    argv = watch.ssh_argv("trading@node.local")
    assert argv[0] == "ssh" and "BatchMode=yes" in argv
    assert argv[-2:] == ["trading@node.local", "sh -s"]


def test_resolve_ssh_target_accepts_the_trading_account_only() -> None:
    assert watch.resolve_ssh_target("") == ""
    assert watch.resolve_ssh_target("node.local") == "trading@node.local"
    assert watch.resolve_ssh_target("trading@node.local") == "trading@node.local"


@pytest.mark.parametrize("rejected", ["root@node.local", "trading@"])
def test_resolve_ssh_target_rejects_other_accounts(rejected: str) -> None:
    with pytest.raises(ValueError):
        watch.resolve_ssh_target(rejected)


def test_resolve_ssh_target_falls_back_to_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(watch.SSH_TARGET_ENV, "node.local")
    assert watch.resolve_ssh_target(None) == "trading@node.local"
    # An explicit empty target means "read locally" and must win over the env.
    assert watch.resolve_ssh_target("") == ""
    monkeypatch.setenv(watch.SSH_TARGET_ENV, "root@node.local")
    with pytest.raises(ValueError):
        watch.resolve_ssh_target(None)


def test_watch_probe_failure_exits_two() -> None:
    def boom(*args: object, **kwargs: object) -> FakeCompleted:
        raise OSError("no ssh binary")

    result = watch.watch_research_signal(
        signal_path="/data/signal.json",
        news_store_path="/data/news.jsonl",
        ssh_target="node.local",
        run=boom,
    )
    assert result.source == "ssh"
    assert result.status == "probe_failed"
    assert result.exit_code == watch.EXIT_PROBE_FAILED


def test_watch_healthy_local_run(tmp_path: Path) -> None:
    signal_path, store_path = write_research_files(tmp_path, NOW, NOW)
    result = watch.watch_research_signal(
        signal_path=signal_path,
        news_store_path=store_path,
        now=NOW,
        run=subprocess.run,
    )
    assert result.source == "local"
    assert result.findings == (), result.findings
    assert result.exit_code == watch.EXIT_CLEAN
    assert result.values["signal_market_regime"] == "bull"
    assert result.values["news_store_records"] == "2"
    assert int(result.values["signal_age_seconds"]) == 0
    assert int(result.values["news_store_age_seconds"]) == 3600
    assert int(result.values["disk_free_bytes"]) > 0


def test_watch_local_run_prefers_the_top_level_value(tmp_path: Path) -> None:
    """News items repeat the key names, so a nested value must never win."""
    signal_path, store_path = write_research_files(tmp_path, NOW, NOW)
    text = Path(signal_path).read_text(encoding="utf-8")
    stale = (NOW - timedelta(days=200)).strftime("%Y-%m-%dT%H:%M:%SZ")
    decoy = text.replace(
        '"sentiment_score": 0.4',
        '"sentiment_score": 0.4,\n      "confidence": 0.99,\n'
        f'      "timestamp_utc": "{stale}"',
    )
    assert decoy != text
    Path(signal_path).write_text(decoy, encoding="utf-8")
    result = watch.watch_research_signal(
        signal_path=signal_path,
        news_store_path=store_path,
        now=NOW,
        run=subprocess.run,
    )
    assert result.findings == (), result.findings
    assert result.values["signal_confidence"] == "0.62"


def test_watch_finds_a_stale_signal_and_a_missing_store(tmp_path: Path) -> None:
    signal_path, _store_path = write_research_files(
        tmp_path, NOW - timedelta(days=8), NOW - timedelta(days=8)
    )
    result = watch.watch_research_signal(
        signal_path=signal_path,
        news_store_path=str(tmp_path / "absent.jsonl"),
        now=NOW,
        run=subprocess.run,
    )
    assert result.exit_code == watch.EXIT_FINDINGS
    assert codes(result.findings) == {"signal_stale", "news_store_missing"}


def test_local_probe_reads_a_real_checkout_layout(tmp_path: Path) -> None:
    signal_path, store_path = write_research_files(tmp_path, NOW, NOW)
    probe = watch.run_probe(signal_path, store_path, run=subprocess.run)
    assert probe.ok, probe.error
    assert probe.values["signal_present"] == "1"
    assert probe.values["signal_timestamp_utc"] == NOW.strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    assert probe.values["signal_sentiment_score"] == "0.31"
    assert probe.values["signal_confidence"] == "0.62"
    assert probe.values["signal_market_regime"] == "bull"
    assert probe.values["news_store_records"] == "2"
    assert probe.values["news_store_newest_fetched_at"] == (
        NOW - timedelta(hours=1)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert int(probe.values["disk_free_bytes"]) > 0


def test_local_probe_reports_missing_files(tmp_path: Path) -> None:
    probe = watch.run_probe(
        str(tmp_path / "absent.json"), str(tmp_path / "absent.jsonl"),
        run=subprocess.run,
    )
    assert probe.ok
    assert codes(watch.evaluate_probe(probe, now=NOW)) == {
        "signal_missing",
        "news_store_missing",
    }


def test_local_probe_tolerates_a_malformed_store(tmp_path: Path) -> None:
    directory = tmp_path / "data"
    directory.mkdir()
    store = directory / "research_news_items.jsonl"
    store.write_text("{ not json\n", encoding="utf-8")
    signal = directory / "research_signal_latest.json"
    signal.write_text('{"timestamp_utc": "2027-01-17T11:54:00Z"}\n', encoding="utf-8")
    probe = watch.run_probe(str(signal), str(store), run=subprocess.run)
    assert probe.ok, probe.error
    assert probe.values["news_store_records"] == "1"
    # A single-line payload has no indented top-level key, so the textual probe
    # cannot see its timestamp either - and that is a finding, not a clean pass.
    assert codes(watch.evaluate_probe(probe, now=NOW)) == {
        "signal_timestamp_unparseable",
        "signal_sentiment_score_unusable",
        "signal_confidence_unusable",
        "signal_risk_score_unusable",
        "signal_market_regime_unusable",
        "news_store_newest_unparseable",
    }


def test_report_marker_is_readable_by_the_task_status_reader(
    tmp_path: Path,
) -> None:
    result = watch.WatchResult(
        source="ssh",
        signal_path="/opt/trading_2/data/research_signal_latest.json",
        news_store_path="/opt/trading_2/data/research_news_items.jsonl",
        ssh_target="trading@node.local",
        values=healthy_payload(),
        findings=(watch.Finding("signal_stale", "the signal is months old"),),
        started=NOW,
        finished=NOW + timedelta(seconds=3),
    )
    report = tmp_path / "results" / "research_watch" / "latest_status.env"
    assert watch.write_report_marker(result, str(report)) is True
    status = read_task_status(report)
    assert status is not None
    assert status["schema_version"] == str(watch.WATCH_SCHEMA_VERSION)
    assert status["status"] == "finding"
    assert status["exit_code"] == str(watch.EXIT_FINDINGS)
    assert status["codes"] == "signal_stale"
    assert status["ssh_target"] == "trading@node.local"
    assert status["signal_market_regime"] == "bull"
    assert int(status["finished_unixtime"]) > int(status["started_unixtime"])


def test_probe_failed_marker_keeps_the_reason_label_safe() -> None:
    result = watch.WatchResult(
        source="ssh",
        signal_path="/data/signal.json",
        news_store_path="/data/news.jsonl",
        ssh_target="trading@node.local",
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
    """The marker is the only record that the watch ran.

    ``reason`` used to fall back to ``probe_failed`` whenever there were no
    finding codes, so a healthy pass published ``status=ok`` next to
    ``reason=probe_failed`` and sent an operator chasing a live feed toward a
    transport problem that never happened.
    """
    result = watch.WatchResult(
        source="local",
        signal_path=watch.DEFAULT_SIGNAL_PATH,
        news_store_path=watch.DEFAULT_NEWS_STORE_PATH,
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


def test_marker_carries_every_declared_key(tmp_path: Path) -> None:
    result = watch.WatchResult(
        source="local",
        signal_path=watch.DEFAULT_SIGNAL_PATH,
        news_store_path=watch.DEFAULT_NEWS_STORE_PATH,
        ssh_target="",
        values={},
        started=NOW,
        finished=NOW,
    )
    values = watch.marker_values(result)
    assert set(values) == set(watch.MARKER_KEYS)
    report = tmp_path / "latest_status.env"
    assert watch.write_report_marker(result, str(report)) is True
    status = read_task_status(report)
    assert status is not None
    assert status["ssh_target"] == "local"
    assert status["findings"] == "0"


def test_notification_text_names_the_problem() -> None:
    result = watch.WatchResult(
        source="ssh",
        signal_path="/data/signal.json",
        news_store_path="/data/news.jsonl",
        ssh_target="trading@node.local",
        findings=(watch.Finding("news_store_missing", "no headline history"),),
    )
    title, body = watch.notification_text(result)
    assert title == "Research signal watch"
    assert "news_store_missing" in body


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
    values["signal_present"] = "0"
    runner = RecordingRun(values)
    result = watch.watch_research_signal(
        signal_path="/data/signal.json",
        news_store_path="/data/news.jsonl",
        ssh_target="node.local",
        notify=True,
        now=NOW,
        run=runner,
    )
    assert result.exit_code == watch.EXIT_FINDINGS
    assert result.notified is False
    assert runner.notify_argv() is None


def test_notification_is_sent_for_a_problem(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(watch.shutil, "which", lambda name: "/usr/bin/notify-send")
    values = healthy_payload()
    values["news_store_records"] = "0"
    runner = RecordingRun(values)
    result = watch.watch_research_signal(
        signal_path="/data/signal.json",
        news_store_path="/data/news.jsonl",
        notify=True,
        now=NOW,
        run=runner,
    )
    assert result.notified is True
    argv = runner.notify_argv()
    assert argv is not None and argv[0] == "/usr/bin/notify-send"
    assert "news_store_empty" in argv[-1]


def test_healthy_run_never_notifies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(watch.shutil, "which", lambda name: "/usr/bin/notify-send")
    runner = RecordingRun(healthy_payload())
    result = watch.watch_research_signal(
        signal_path="/data/signal.json",
        news_store_path="/data/news.jsonl",
        notify=True,
        now=NOW,
        run=runner,
    )
    assert result.notified is False
    assert runner.notify_argv() is None


def test_cli_json_reports_a_healthy_signal(tmp_path: Path) -> None:
    # The CLI probes the real clock, so this fixture is stamped against it.
    now = datetime.now(UTC)
    signal_path, store_path = write_research_files(tmp_path, now, now)
    report = tmp_path / "marker.env"
    exit_code = cli.main(
        [
            "--signal-path", signal_path,
            "--news-store", store_path,
            "--report-file", str(report),
            "--json",
        ]
    )
    assert exit_code == watch.EXIT_CLEAN
    status = read_task_status(report)
    assert status is not None and status["status"] == "ok"


def test_cli_reports_findings_and_writes_the_marker(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    signal_path, store_path = write_research_files(
        tmp_path, now - timedelta(days=9), now - timedelta(days=9)
    )
    report = tmp_path / "marker.env"
    exit_code = cli.main(
        [
            "--signal-path", signal_path,
            "--news-store", store_path,
            "--report-file", str(report),
        ]
    )
    assert exit_code == watch.EXIT_FINDINGS
    status = read_task_status(report)
    assert status is not None and status["status"] == "finding"
    assert "signal_stale" in status["codes"]


def test_cli_refuses_a_non_trading_ssh_target(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = cli.main(
        ["--ssh-target", "root@node.local", "--no-report", "--json"]
    )
    assert exit_code == watch.EXIT_PROBE_FAILED
    assert "refusing to probe" in capsys.readouterr().err


def test_cli_environment_supplies_the_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(watch.SSH_TARGET_ENV, "root@node.local")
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


def test_cli_paths_and_report_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(watch.SIGNAL_PATH_ENV, raising=False)
    monkeypatch.delenv(watch.NEWS_STORE_PATH_ENV, raising=False)
    monkeypatch.delenv(watch.REPORT_PATH_ENV, raising=False)
    assert watch.resolve_signal_path(None) == watch.DEFAULT_SIGNAL_PATH
    assert watch.resolve_news_store_path(None) == watch.DEFAULT_NEWS_STORE_PATH
    assert watch.resolve_signal_path(" /other ") == "/other"
    monkeypatch.setenv(watch.SIGNAL_PATH_ENV, "/from/env.json")
    monkeypatch.setenv(watch.NEWS_STORE_PATH_ENV, "/from/store.jsonl")
    assert watch.resolve_signal_path(None) == "/from/env.json"
    assert watch.resolve_news_store_path(None) == "/from/store.jsonl"
    assert watch.resolve_report_path(None) == watch.DEFAULT_REPORT_PATH
    assert cli.report_path_for(cli.build_parser().parse_args(["--no-report"])) == ""
