"""Guard the alert-relay preflight that makes alert delivery verifiable.

The relay forwards Alertmanager to a private HTTPS receiver whose credential is
deliberately not in Git, so no CI job can tell a working alerting path from a
deployment that never delivers. ``src.alert_relay_preflight.py`` is the host-side
check, and these tests pin the behaviour that matters operationally: every
unusable input is a finding rather than a guess, the probe never runs while a
static check failed, and the run summary is a ``src.task_status`` marker the
generic scheduled-task alerts already understand.

Ownership is asserted through ``expected_owner`` rather than by chown-ing a
temporary file, so the suite is deterministic for both a root and an unprivileged
CI runner while still exercising the real ``pwd``/``grp`` lookup.
"""

from __future__ import annotations

import grp
import io
import json
import os
import pwd
import stat
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

from scripts.check_alert_relay_config import main
from src.alert_relay_preflight import (
    DEFAULT_ALERTMANAGER_FILE,
    DEFAULT_ENV_FILE,
    DEFAULT_RELAY_PORT,
    DEFAULT_REPORT_PATH,
    EXIT_CLEAN,
    EXIT_DELIVERY_FAILED,
    EXIT_FINDINGS,
    MARKER_KEYS,
    PREFLIGHT_SCHEMA_VERSION,
    PreflightResult,
    marker_values,
    probe_relay,
    probe_requested,
    read_alertmanager_webhook_urls,
    read_env_file,
    read_report_marker,
    relay_endpoint,
    resolve_alertmanager_file,
    resolve_env_file,
    resolve_report_path,
    run_preflight,
    synthetic_alert_payload,
    write_report_marker,
)

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
GOOD_URL = "https://alerts.example.org/trading/secret-token"


class _Response:
    def __init__(self, status: int = 204) -> None:
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None


def _http_error(code: int, body: bytes = b"receiver rejected") -> HTTPError:
    return HTTPError(
        relay_endpoint(DEFAULT_RELAY_PORT), code, "Bad Gateway",
        {"Content-Type": "text/plain"}, io.BytesIO(body),
    )


def write_env_file(
    tmp_path: Path,
    *,
    url: str = GOOD_URL,
    port: str | None = None,
    mode: int = 0o640,
    text: str | None = None,
) -> Path:
    path = tmp_path / "trading-alert-relay.env"
    if text is None:
        text = f"ALERT_WEBHOOK_URL={url}\n"
        if port:
            text += f"ALERT_RELAY_PORT={port}\n"
    path.write_text(text, encoding="utf-8")
    os.chmod(path, mode)
    return path


def write_alertmanager(
    tmp_path: Path,
    *,
    name: str = "alertmanager.yml",
    url: str = "http://127.0.0.1:9095/alerts",
    send_resolved: str = "true",
) -> Path:
    path = tmp_path / name
    path.write_text(
        "route:\n  receiver: trading-private-webhook\n\n"
        "receivers:\n  - name: trading-private-webhook\n    webhook_configs:\n"
        f"      - url: {url}\n        send_resolved: {send_resolved}\n",
        encoding="utf-8",
    )
    return path


def owner_of(path: Path) -> str:
    info = path.stat()
    return f"{pwd.getpwuid(info.st_uid).pw_name}:{grp.getgrgid(info.st_gid).gr_name}"


def check(tmp_path: Path, env_file: str | Path, alertmanager_file: str | Path,
          **kwargs) -> PreflightResult:
    """Run the preflight expecting the temporary file's real owner."""
    path = Path(env_file)
    expected_owner = owner_of(path) if path.exists() else ""
    return run_preflight(
        env_file=str(path),
        alertmanager_file=str(alertmanager_file),
        expected_owner=expected_owner,
        now=NOW,
        **kwargs,
    )


def codes(result: PreflightResult) -> list[str]:
    return [finding.code for finding in result.findings]


def test_clean_configuration_reports_no_findings(tmp_path) -> None:
    result = check(tmp_path, write_env_file(tmp_path), write_alertmanager(tmp_path))
    assert result.findings == ()
    assert result.exit_code == EXIT_CLEAN
    assert result.reason == "config_ok"
    assert result.relay_port == DEFAULT_RELAY_PORT
    assert result.mode == 0o640
    assert result.webhook_url == GOOD_URL


def test_missing_env_file_is_a_finding_not_a_guess(tmp_path) -> None:
    result = check(tmp_path, tmp_path / "absent.env", write_alertmanager(tmp_path))
    assert "env_file_missing" in codes(result)
    assert "webhook_url_missing" in codes(result)
    assert result.exit_code == EXIT_FINDINGS
    assert result.reason == "config_findings"
    assert result.owner == ""
    assert result.mode == 0


def test_env_file_reader_is_fail_closed(tmp_path) -> None:
    env_file = write_env_file(tmp_path, text="# only a comment\nALERT_WEBHOOK_URL=\n")
    assert read_env_file(env_file) == {"ALERT_WEBHOOK_URL": ""}
    assert read_env_file(tmp_path / "absent.env") == {}
    quoted = write_env_file(tmp_path, text='export ALERT_WEBHOOK_URL="https://a.test/h"\n')
    assert read_env_file(quoted) == {"ALERT_WEBHOOK_URL": "https://a.test/h"}


def test_placeholder_url_is_rejected(tmp_path) -> None:
    env_file = write_env_file(
        tmp_path, url="https://alerts.example.invalid/trading/<private-token>")
    result = check(tmp_path, env_file, write_alertmanager(tmp_path))
    assert "webhook_url_placeholder" in codes(result)


@pytest.mark.parametrize("url", [
    "http://alerts.example.org/hook",
    "https://127.0.0.1:8443/hook",
    "https:///hook",
    "not a url",
])
def test_insecure_or_unusable_urls_are_rejected(tmp_path, url: str) -> None:
    result = check(tmp_path, write_env_file(tmp_path, url=url), write_alertmanager(tmp_path))
    assert result.exit_code == EXIT_FINDINGS
    assert result.findings


def test_wrong_mode_is_a_finding(tmp_path) -> None:
    env_file = write_env_file(tmp_path, mode=0o644)
    result = check(tmp_path, env_file, write_alertmanager(tmp_path))
    assert "env_file_mode" in codes(result)
    assert "0644" in "".join(finding.message for finding in result.findings)


def test_wrong_owner_is_a_finding(tmp_path) -> None:
    env_file = write_env_file(tmp_path)
    result = run_preflight(
        env_file=str(env_file),
        alertmanager_file=str(write_alertmanager(tmp_path)),
        expected_owner="some-other:account",
        now=NOW,
    )
    assert "env_file_owner" in codes(result)
    assert owner_of(env_file) in "".join(finding.message for finding in result.findings)


def test_invalid_relay_port_is_reported(tmp_path) -> None:
    env_file = write_env_file(tmp_path, port="not-a-port")
    result = check(tmp_path, env_file, write_alertmanager(tmp_path))
    assert "relay_port_invalid" in codes(result)
    assert result.relay_port == DEFAULT_RELAY_PORT

    out_of_range = write_env_file(tmp_path, port="70000")
    assert "relay_port_invalid" in codes(check(tmp_path, out_of_range, write_alertmanager(tmp_path)))


def test_alertmanager_must_point_at_the_relay_port(tmp_path) -> None:
    env_file = write_env_file(tmp_path, port="9096")
    result = check(tmp_path, env_file, write_alertmanager(tmp_path))
    assert "alertmanager_relay_url" in codes(result)

    fixed = write_alertmanager(tmp_path, name="fixed.yml",
                               url="http://127.0.0.1:9096/alerts")
    assert check(tmp_path, env_file, fixed).findings == ()


def test_alertmanager_without_send_resolved_is_a_finding(tmp_path) -> None:
    alertmanager = write_alertmanager(tmp_path, send_resolved="false")
    result = check(tmp_path, write_env_file(tmp_path), alertmanager)
    assert "alertmanager_send_resolved" in codes(result)


def test_missing_alertmanager_config_is_a_finding(tmp_path) -> None:
    result = check(tmp_path, write_env_file(tmp_path), tmp_path / "absent.yml")
    assert "alertmanager_file_missing" in codes(result)
    urls, send_resolved = read_alertmanager_webhook_urls(tmp_path / "absent.yml")
    assert urls == ()
    assert send_resolved is None


def test_alertmanager_without_webhook_receiver_is_a_finding(tmp_path) -> None:
    path = tmp_path / "email-only.yml"
    path.write_text(
        "receivers:\n  - name: trading-email\n    email_configs:\n"
        "      to: ops@example.org\n",
        encoding="utf-8",
    )
    result = check(tmp_path, write_env_file(tmp_path), path)
    assert "alertmanager_no_webhook" in codes(result)


def test_repository_alertmanager_template_matches_the_relay_default() -> None:
    """The shipped template must be internally consistent for a fresh install."""
    urls, send_resolved = read_alertmanager_webhook_urls(ROOT / "deploy" / "alertmanager.yml")
    assert urls == (relay_endpoint(DEFAULT_RELAY_PORT),)
    assert send_resolved is True


def test_probe_is_skipped_while_a_static_check_failed(tmp_path) -> None:
    calls: list[str] = []

    def post(request, timeout: int):
        calls.append(request.full_url)
        return _Response()

    result = check(tmp_path, tmp_path / "absent.env", write_alertmanager(tmp_path),
                   probe=True, post=post)
    assert calls == []
    assert not result.probe_attempted
    assert result.exit_code == EXIT_FINDINGS


def test_probe_success_is_delivery_evidence(tmp_path) -> None:
    seen: dict[str, object] = {}

    def post(request, timeout: int):
        seen["url"] = request.full_url
        seen["method"] = request.get_method()
        seen["body"] = json.loads(request.data)
        seen["timeout"] = timeout
        return _Response(204)

    result = check(tmp_path, write_env_file(tmp_path), write_alertmanager(tmp_path),
                   probe=True, post=post)
    assert result.findings == ()
    assert result.probe_status == 204
    assert result.probe_error == ""
    assert result.exit_code == EXIT_CLEAN
    assert result.reason == "delivery_verified"
    assert seen["url"] == "http://127.0.0.1:9095/alerts"
    assert seen["method"] == "POST"
    assert seen["timeout"] == 5
    assert seen["body"]["status"] == "firing"


def test_probe_failure_exits_two(tmp_path) -> None:
    def post(_request, timeout: int):
        raise _http_error(502)

    result = check(tmp_path, write_env_file(tmp_path), write_alertmanager(tmp_path),
                   probe=True, post=post)
    assert result.probe_status == 502
    assert "receiver rejected" in result.probe_error
    assert result.exit_code == EXIT_DELIVERY_FAILED
    assert result.reason == "delivery_failed"


def test_probe_of_a_stopped_relay_reports_connection_error() -> None:
    def post(_request, timeout: int):
        raise URLError("[Errno 111] Connection refused")

    status, error = probe_relay(DEFAULT_RELAY_PORT, b"{}", post=post)
    assert status == 0
    assert "Connection refused" in error


def test_non_2xx_relay_answer_is_a_failure() -> None:
    status, error = probe_relay(
        DEFAULT_RELAY_PORT, b"{}", post=lambda _r, timeout: _Response(404))
    assert status == 404
    assert error == "relay returned HTTP 404"


def test_synthetic_payload_is_an_alertmanager_object() -> None:
    payload = json.loads(synthetic_alert_payload(NOW))
    assert isinstance(payload, dict)
    assert payload["status"] == "firing"
    assert payload["receiver"] == "trading-private-webhook"
    assert payload["commonLabels"]["alertname"] == "TradingAlertRelayPreflight"
    assert payload["alerts"][0]["startsAt"] == NOW.isoformat()


def test_marker_round_trip_uses_the_task_status_format(tmp_path) -> None:
    result = check(tmp_path, write_env_file(tmp_path), write_alertmanager(tmp_path))
    marker = tmp_path / "results" / "alert_relay" / "latest_status.env"
    assert write_report_marker(str(marker), marker_values(result))
    values = read_report_marker(str(marker))
    assert values is not None
    assert values["schema_version"] == str(PREFLIGHT_SCHEMA_VERSION)
    assert values["exit_code"] == "0"
    assert values["reason"] == "config_ok"
    assert values["findings"] == "0"
    assert values["codes"] == ""
    assert values["probe_attempted"] == "0"
    assert values["env_file_mode"] == "0640"
    assert int(values["finished_unixtime"]) >= int(NOW.timestamp())
    # The generic scheduled-task alerts read exactly these two keys.
    for key in ("exit_code", "finished_unixtime"):
        assert key in MARKER_KEYS


def test_marker_records_the_findings_that_failed(tmp_path) -> None:
    result = check(tmp_path, tmp_path / "absent.env", write_alertmanager(tmp_path))
    values = marker_values(result)
    assert values["exit_code"] == EXIT_FINDINGS
    assert values["status"] == "incomplete"
    assert values["env_file_present"] == 0
    assert values["findings"] == len(result.findings)
    assert "env_file_missing" in values["codes"]


def test_marker_write_failure_is_reported(tmp_path) -> None:
    assert write_report_marker("", {}) is False
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    assert write_report_marker(str(blocker / "nested" / "latest_status.env"), {}) is False


def test_environment_resolution_matches_the_units(tmp_path, monkeypatch) -> None:
    for name in (
        "TRADING_ALERT_RELAY_ENV_FILE",
        "TRADING_ALERTMANAGER_CONFIG",
        "TRADING_ALERT_RELAY_PREFLIGHT_REPORT",
    ):
        monkeypatch.delenv(name, raising=False)
    assert resolve_env_file() == DEFAULT_ENV_FILE
    assert resolve_alertmanager_file() == DEFAULT_ALERTMANAGER_FILE
    assert resolve_report_path() == DEFAULT_REPORT_PATH
    monkeypatch.setenv("TRADING_ALERT_RELAY_ENV_FILE", str(tmp_path / "relay.env"))
    monkeypatch.setenv("TRADING_ALERTMANAGER_CONFIG", str(tmp_path / "am.yml"))
    monkeypatch.setenv("TRADING_ALERT_RELAY_PREFLIGHT_REPORT", "off")
    assert resolve_env_file() == str(tmp_path / "relay.env")
    assert resolve_alertmanager_file() == str(tmp_path / "am.yml")
    assert resolve_report_path() == ""


def test_units_agree_with_the_module_defaults() -> None:
    """The systemd unit must not drift from what the reader resolves."""
    unit = (ROOT / "deploy" / "alert-relay-preflight.service").read_text(encoding="utf-8")
    assert f"Environment=TRADING_ALERT_RELAY_ENV_FILE={DEFAULT_ENV_FILE}" in unit
    assert f"Environment=TRADING_ALERTMANAGER_CONFIG={DEFAULT_ALERTMANAGER_FILE}" in unit
    timer = (ROOT / "deploy" / "alert-relay-preflight.timer").read_text(encoding="utf-8")
    assert timer.count("Unit=alert-relay-preflight.service") == 1


def test_probe_is_opt_in(monkeypatch) -> None:
    monkeypatch.delenv("TRADING_ALERT_RELAY_PREFLIGHT_PROBE", raising=False)
    assert probe_requested() is False
    monkeypatch.setenv("TRADING_ALERT_RELAY_PREFLIGHT_PROBE", "1")
    assert probe_requested() is True


def test_cli_reports_findings_and_writes_the_marker(tmp_path, capsys) -> None:
    env_file = write_env_file(tmp_path, url="http://insecure.example.org/hook")
    marker = tmp_path / "preflight.env"
    exit_code = main([
        "--env-file", str(env_file),
        "--alertmanager-file", str(write_alertmanager(tmp_path)),
        "--report-file", str(marker),
        "--expect-owner", owner_of(env_file),
    ])
    assert exit_code == EXIT_FINDINGS
    assert "webhook_url_not_https" in capsys.readouterr().out
    values = read_report_marker(str(marker))
    assert values is not None and values["exit_code"] == "1"


def test_cli_probe_flag_reaches_the_relay(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("TRADING_ALERT_RELAY_PREFLIGHT_PROBE", raising=False)
    seen: list[str] = []

    def fake_post(request, timeout: int):
        seen.append(request.full_url)
        return _Response(204)

    monkeypatch.setattr("scripts.check_alert_relay_config.urlopen", fake_post)
    env_file = write_env_file(tmp_path)
    exit_code = main([
        "--env-file", str(env_file),
        "--alertmanager-file", str(write_alertmanager(tmp_path)),
        "--probe", "--no-report",
        "--expect-owner", owner_of(env_file),
    ])
    assert exit_code == EXIT_CLEAN
    assert seen == ["http://127.0.0.1:9095/alerts"]
    assert "accepted (HTTP 204)" in capsys.readouterr().out


def test_cli_json_output_is_machine_readable(tmp_path, capsys) -> None:
    env_file = write_env_file(tmp_path)
    exit_code = main([
        "--env-file", str(env_file),
        "--alertmanager-file", str(write_alertmanager(tmp_path)),
        "--no-report", "--json",
        "--expect-owner", owner_of(env_file),
    ])
    assert exit_code == EXIT_CLEAN
    payload = json.loads(capsys.readouterr().out)
    assert payload["reason"] == "config_ok"
    assert payload["relay_port"] == DEFAULT_RELAY_PORT


def test_cli_env_probe_setting_is_honoured_and_can_be_overridden(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("TRADING_ALERT_RELAY_PREFLIGHT_PROBE", "1")
    called: list[str] = []

    def fake_post(request, timeout: int):
        called.append(request.full_url)
        return _Response(204)

    monkeypatch.setattr("scripts.check_alert_relay_config.urlopen", fake_post)
    env_file = write_env_file(tmp_path)
    args = [
        "--env-file", str(env_file),
        "--alertmanager-file", str(write_alertmanager(tmp_path)),
        "--no-report",
        "--expect-owner", owner_of(env_file),
    ]
    assert main(args) == EXIT_CLEAN
    assert called

    called.clear()
    assert main([*args, "--no-probe"]) == EXIT_CLEAN
    assert called == []


def test_preflight_never_writes_to_the_files_it_checks(tmp_path) -> None:
    env_file = write_env_file(tmp_path)
    alertmanager = write_alertmanager(tmp_path)
    before = (env_file.read_bytes(), alertmanager.read_bytes())
    before_modes = (
        stat.S_IMODE(env_file.stat().st_mode),
        stat.S_IMODE(alertmanager.stat().st_mode),
    )
    check(tmp_path, env_file, alertmanager)
    assert (env_file.read_bytes(), alertmanager.read_bytes()) == before
    assert (
        stat.S_IMODE(env_file.stat().st_mode),
        stat.S_IMODE(alertmanager.stat().st_mode),
    ) == before_modes
