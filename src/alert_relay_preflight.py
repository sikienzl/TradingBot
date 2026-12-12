"""Preflight checks for the alert relay and its private receiver.

``scripts/alert_webhook_relay.py`` forwards every Alertmanager webhook to the
HTTPS endpoint in ``/etc/trading-alert-relay.env``, and ``deploy/alertmanager.yml``
posts to the relay on loopback. None of that is verified after installation: a
missing env file, a placeholder URL, a wrong file mode or an Alertmanager
receiver pointing at a port the relay does not bind all leave a deployment that
silently never delivers an alert. The audit calls exactly this the open item for
monitoring - the credential is deliberately not in Git, so nothing in CI can see
whether the host-side configuration is actually usable.

This module is the read-only check an operator runs on the host. Contract:

* It never writes to the relay configuration, never restarts a unit and never
  contacts anything except the loopback relay, and only when ``probe`` is set.
  Static checks alone cannot tell a reachable receiver from an unreachable one,
  so the probe is the part that proves delivery - and it is opt-in because a
  probe is a real notification.
* Every check fails closed: an unreadable, missing or malformed input is a
  finding, never a guess. A preflight that cannot read its inputs must not
  report the alerting path as healthy.
* The result is published as a ``src.task_status`` marker, so the generic
  ``TradingScheduledTask*`` rules cover a preflight that fails or never runs.
"""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from .task_status import read_task_status

PREFLIGHT_SCHEMA_VERSION = 1

ENV_FILE_ENV = "TRADING_ALERT_RELAY_ENV_FILE"
DEFAULT_ENV_FILE = "/etc/trading-alert-relay.env"
ALERTMANAGER_FILE_ENV = "TRADING_ALERTMANAGER_CONFIG"
DEFAULT_ALERTMANAGER_FILE = "/etc/alertmanager/alertmanager.yml"
REPORT_PATH_ENV = "TRADING_ALERT_RELAY_PREFLIGHT_REPORT"
DEFAULT_REPORT_PATH = "results/alert_relay/latest_status.env"
PROBE_ENV = "TRADING_ALERT_RELAY_PREFLIGHT_PROBE"

WEBHOOK_URL_KEY = "ALERT_WEBHOOK_URL"
RELAY_PORT_KEY = "ALERT_RELAY_PORT"
DEFAULT_RELAY_PORT = 9095
RELAY_HOST = "127.0.0.1"
RELAY_PATH = "/alerts"
PROBE_TIMEOUT_SECONDS = 5

EXPECTED_OWNER = "root:trading"
EXPECTED_MODE = 0o640

# Exit codes are stable so a systemd unit or wrapper can act on them.
EXIT_CLEAN = 0
EXIT_FINDINGS = 1
EXIT_DELIVERY_FAILED = 2

# Minimal Alertmanager config reader: the webhook receiver URL and whether
# resolved notifications are enabled. No YAML dependency, same style as
# ``tests/test_alert_rules.py``. MULTILINE because the whole file is scanned.
WEBHOOK_URL_LINE = re.compile(r"^\s*(?:-\s*)?url:\s*(\S+)\s*$", re.MULTILINE)
SEND_RESOLVED_LINE = re.compile(r"^\s*send_resolved:\s*(\S+)\s*$", re.MULTILINE)

MARKER_KEYS = (
    "schema_version",
    "status",
    "reason",
    "exit_code",
    "started_unixtime",
    "finished_unixtime",
    "env_file",
    "env_file_present",
    "env_file_owner",
    "env_file_mode",
    "webhook_url_configured",
    "relay_port",
    "alertmanager_file",
    "alertmanager_file_present",
    "alertmanager_webhook_urls",
    "alertmanager_send_resolved",
    "findings",
    "codes",
    "probe_attempted",
    "probe_status",
    "probe_error",
)


@dataclass(frozen=True)
class Finding:
    """One failed check: a stable code plus an operator-readable message."""

    code: str
    message: str


@dataclass(frozen=True)
class PreflightResult:
    """Outcome of one preflight pass."""

    env_file: str
    alertmanager_file: str
    values: Mapping[str, str] = field(default_factory=dict)
    findings: tuple[Finding, ...] = ()
    owner: str = ""
    mode: int = 0
    alertmanager_urls: tuple[str, ...] = ()
    send_resolved: bool | None = None
    probe_status: int | None = None
    probe_error: str = ""
    started: datetime = field(default_factory=lambda: datetime.now(UTC))
    finished: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def relay_port(self) -> int:
        raw = self.values.get(RELAY_PORT_KEY, "").strip()
        try:
            return int(raw)
        except ValueError:
            return DEFAULT_RELAY_PORT

    @property
    def webhook_url(self) -> str:
        return self.values.get(WEBHOOK_URL_KEY, "").strip()

    @property
    def probe_attempted(self) -> bool:
        return self.probe_status is not None

    @property
    def exit_code(self) -> int:
        if self.findings:
            return EXIT_FINDINGS
        if self.probe_error:
            return EXIT_DELIVERY_FAILED
        return EXIT_CLEAN

    @property
    def reason(self) -> str:
        if self.findings:
            return "config_findings"
        if self.probe_error:
            return "delivery_failed"
        if self.probe_attempted:
            return "delivery_verified"
        return "config_ok"


def env_flag(name: str, default: bool, environ: Mapping[str, str] | None = None) -> bool:
    raw = (os.environ if environ is None else environ).get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "y", "on")


def resolve_env_file(environ: Mapping[str, str] | None = None) -> str:
    raw = (os.environ if environ is None else environ).get(ENV_FILE_ENV)
    return raw.strip() if raw and raw.strip() else DEFAULT_ENV_FILE


def resolve_alertmanager_file(environ: Mapping[str, str] | None = None) -> str:
    raw = (os.environ if environ is None else environ).get(ALERTMANAGER_FILE_ENV)
    return raw.strip() if raw and raw.strip() else DEFAULT_ALERTMANAGER_FILE


def resolve_report_path(environ: Mapping[str, str] | None = None) -> str:
    """Where the run summary marker is written; ``none`` disables the marker."""
    raw = (os.environ if environ is None else environ).get(REPORT_PATH_ENV)
    if raw is None:
        return DEFAULT_REPORT_PATH
    if raw.strip().lower() in ("", "off", "none", "false", "no", "disabled"):
        return ""
    return raw.strip()


def probe_requested(environ: Mapping[str, str] | None = None) -> bool:
    """Delivery probing is opt-in: a probe is a real notification."""
    return env_flag(PROBE_ENV, False, environ)


def _account_user(uid: int) -> str:
    try:
        import pwd
    except ImportError:  # pragma: no cover - non-POSIX platform
        return str(uid)
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def _account_group(gid: int) -> str:
    try:
        import grp
    except ImportError:  # pragma: no cover - non-POSIX platform
        return str(gid)
    try:
        return grp.getgrgid(gid).gr_name
    except KeyError:
        return str(gid)


def parse_env_line(line: str) -> tuple[str, str] | None:
    """Parse one KEY=value line without regular-expression backtracking."""
    stripped = line.strip()
    if stripped.startswith("export "):
        stripped = stripped[7:].lstrip()
    if "=" not in stripped:
        return None
    key, value = stripped.split("=", 1)
    key = key.strip()
    if not key or not key[0].isalpha() or not all(ch.isalnum() or ch == "_" for ch in key):
        return None
    return key, value.strip().strip('"').strip("'")


def read_env_file(path: Path) -> dict[str, str]:
    """Parse a relay environment file. An unreadable file yields no values."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    values: dict[str, str] = {}
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        result = parse_env_line(line)
        if result is None:
            continue
        key, value = result
        values[key] = value
    return values


def _octal(mode: int) -> str:
    return f"{stat.S_IMODE(mode):04o}"


def check_env_file(
    path: Path,
    values: Mapping[str, str],
    *,
    expected_owner: str = EXPECTED_OWNER,
    expected_mode: int = EXPECTED_MODE,
) -> list[Finding]:
    """Presence, ownership, mode and content of the relay environment file."""
    findings: list[Finding] = []
    try:
        info = path.stat()
    except OSError:
        return [Finding("env_file_missing", f"{path} does not exist or is not readable")]
    owner = f"{_account_user(info.st_uid)}:{_account_group(info.st_gid)}"
    if owner != expected_owner:
        findings.append(
            Finding(
                "env_file_owner",
                f"{path} is owned by {owner}, expected {expected_owner}",
            )
        )
    mode = stat.S_IMODE(info.st_mode)
    if mode != expected_mode:
        findings.append(
            Finding(
                "env_file_mode",
                f"{path} has mode {_octal(info.st_mode)}, "
                f"expected {expected_mode:o}",
            )
        )
    if not values:
        findings.append(Finding("env_file_empty", f"{path} sets no values"))
    return findings


def check_webhook_url(url: str) -> list[Finding]:
    """The receiver must be a real HTTPS endpoint, never a template value."""
    if not url:
        return [Finding("webhook_url_missing", f"{WEBHOOK_URL_KEY} is not set")]
    findings: list[Finding] = []
    parsed = urlparse(url)
    if parsed.scheme != "https":
        findings.append(
            Finding("webhook_url_not_https", f"{WEBHOOK_URL_KEY} must use https://")
        )
    if not parsed.netloc:
        findings.append(
            Finding("webhook_url_invalid", f"{WEBHOOK_URL_KEY} has no host")
        )
    if is_placeholder_url(url):
        findings.append(
            Finding(
                "webhook_url_placeholder",
                f"{WEBHOOK_URL_KEY} still contains the template placeholder",
            )
        )
    return findings


def check_relay_port(values: Mapping[str, str]) -> list[Finding]:
    """The relay port must be a usable TCP port when it is set at all."""
    raw = values.get(RELAY_PORT_KEY)
    if raw is None or not raw.strip():
        return []
    try:
        port = int(raw.strip())
    except ValueError:
        return [Finding("relay_port_invalid", f"{RELAY_PORT_KEY}={raw!r} is not a number")]
    if not 1 <= port <= 65535:
        return [Finding("relay_port_invalid", f"{RELAY_PORT_KEY}={port} is out of range")]
    return []


def read_alertmanager_webhook_urls(path: Path) -> tuple[tuple[str, ...], bool | None]:
    """Webhook receiver URLs and ``send_resolved`` from an Alertmanager config."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return (), None
    urls = tuple(
        match.group(1).strip('"').strip("'")
        for match in WEBHOOK_URL_LINE.finditer(text)
        if "url:" in match.group(0)
    )
    resolved = SEND_RESOLVED_LINE.search(text)
    if resolved is None:
        return urls, None
    return urls, resolved.group(1).strip().lower() in ("true", "yes", "on", "1")


def check_alertmanager_wiring(
    path: Path, urls: tuple[str, ...], send_resolved: bool | None, port: int
) -> list[Finding]:
    """Alertmanager must post to the loopback relay the relay unit actually binds."""
    if not path.exists():
        return [Finding("alertmanager_file_missing", f"{path} does not exist")]
    findings: list[Finding] = []
    if not urls:
        findings.append(
            Finding("alertmanager_no_webhook", f"{path} configures no webhook receiver")
        )
    expected = f"http://{RELAY_HOST}:{port}{RELAY_PATH}"  # NOSONAR python:S5332 - loopback-only relay
    if urls and expected not in urls:
        findings.append(
            Finding(
                "alertmanager_relay_url",
                f"{path} posts to {', '.join(urls)}, expected {expected}",
            )
        )
    if send_resolved is not True:
        findings.append(
            Finding(
                "alertmanager_send_resolved",
                f"{path} must set send_resolved: true so a resolved alert is delivered",
            )
        )
    return findings


def relay_endpoint(port: int) -> str:
    return f"http://{RELAY_HOST}:{int(port)}{RELAY_PATH}"  # NOSONAR python:S5332 - loopback-only relay


def synthetic_alert_payload(now: datetime | None = None) -> bytes:
    """An Alertmanager-shaped payload that is obviously a preflight test."""
    stamp = now or datetime.now(UTC)
    payload = {
        "version": "4",
        "groupKey": '{}/{}:{alertname="TradingAlertRelayPreflight"}',
        "status": "firing",
        "receiver": "trading-private-webhook",
        "groupLabels": {"alertname": "TradingAlertRelayPreflight"},
        "commonLabels": {"alertname": "TradingAlertRelayPreflight", "severity": "info"},
        "commonAnnotations": {
            "summary": "Trading alert relay preflight",
            "description": (
                "Configuration test from scripts/check_alert_relay_config.py. "
                "No action is required; it proves the relay reached this receiver."
            ),
        },
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": "TradingAlertRelayPreflight",
                    "severity": "info",
                    "instance": "preflight",
                },
                "annotations": {
                    "summary": "Trading alert relay preflight",
                    "description": "Test notification - no action required.",
                },
                "startsAt": stamp.isoformat(),
                "endsAt": "0001-01-01T00:00:00Z",
            }
        ],
        "startsAt": stamp.isoformat(),
        "endsAt": "0001-01-01T00:00:00Z",
    }
    return json.dumps(payload, sort_keys=True).encode("utf-8")


def _error_reason(exc: HTTPError) -> str:
    try:
        body = exc.read().decode("utf-8", "replace").strip()
    except (OSError, ValueError):
        body = ""
    return f"HTTP {exc.code} {body or exc.reason}"[:200]


def probe_relay(port: int, payload: bytes, *, post=urlopen) -> tuple[int, str]:
    """POST a test payload to the loopback relay.

    The relay answers 204 only after its own HTTPS receiver accepted the
    payload, so a 204 is delivery evidence and a 502 is the receiver failing.
    """
    request = Request(
        relay_endpoint(port),
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with post(request, timeout=PROBE_TIMEOUT_SECONDS) as response:
            status = int(response.status)
    except HTTPError as exc:
        return exc.code, _error_reason(exc)
    except (OSError, URLError) as exc:
        return 0, str(exc)
    if not 200 <= status < 300:
        return status, f"relay returned HTTP {status}"
    return status, ""


def run_preflight(
    *,
    env_file: str | None = None,
    alertmanager_file: str | None = None,
    probe: bool = False,
    expected_owner: str = EXPECTED_OWNER,
    expected_mode: int = EXPECTED_MODE,
    post=urlopen,
    now: datetime | None = None,
) -> PreflightResult:
    """Run every check. Nothing here mutates a deployment."""
    started = now or datetime.now(UTC)
    env_path = Path(env_file if env_file is not None else resolve_env_file())
    alertmanager_path = Path(
        alertmanager_file if alertmanager_file is not None else resolve_alertmanager_file()
    )
    values = read_env_file(env_path)
    findings: list[Finding] = list(
        check_env_file(
            env_path, values, expected_owner=expected_owner, expected_mode=expected_mode
        )
    )
    findings.extend(check_webhook_url(values.get(WEBHOOK_URL_KEY, "").strip()))
    findings.extend(check_relay_port(values))
    port = _port_of(values)
    urls, send_resolved = read_alertmanager_webhook_urls(alertmanager_path)
    findings.extend(
        check_alertmanager_wiring(alertmanager_path, urls, send_resolved, port)
    )

    try:
        info: os.stat_result | None = env_path.stat()
    except OSError:
        info = None

    probe_status: int | None = None
    probe_error = ""
    if probe and not findings:
        probe_status, probe_error = probe_relay(
            port, synthetic_alert_payload(started), post=post
        )

    return PreflightResult(
        env_file=str(env_path),
        alertmanager_file=str(alertmanager_path),
        values=dict(values),
        findings=tuple(findings),
        owner="" if info is None else f"{_account_user(info.st_uid)}:{_account_group(info.st_gid)}",
        mode=0 if info is None else stat.S_IMODE(info.st_mode),
        alertmanager_urls=urls,
        send_resolved=send_resolved,
        probe_status=probe_status,
        probe_error=probe_error,
        started=started,
        finished=datetime.now(UTC),
    )


def _port_of(values: Mapping[str, str]) -> int:
    raw = values.get(RELAY_PORT_KEY, "").strip()
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_RELAY_PORT


def marker_values(result: PreflightResult) -> dict[str, Any]:
    """The run summary in ``src.task_status`` form."""
    return {
        "schema_version": PREFLIGHT_SCHEMA_VERSION,
        "status": "complete" if result.exit_code == EXIT_CLEAN else "incomplete",
        "reason": result.reason,
        "exit_code": result.exit_code,
        "started_unixtime": int(result.started.timestamp()),
        "finished_unixtime": int(result.finished.timestamp()),
        "env_file": result.env_file,
        "env_file_present": int(bool(result.values)),
        "env_file_owner": result.owner,
        "env_file_mode": f"{result.mode:04o}" if result.mode else "",
        "webhook_url_configured": int(bool(result.webhook_url)),
        "relay_port": result.relay_port,
        "alertmanager_file": result.alertmanager_file,
        "alertmanager_file_present": int(bool(result.alertmanager_urls
                                               or result.send_resolved is not None)),
        "alertmanager_webhook_urls": ",".join(result.alertmanager_urls),
        "alertmanager_send_resolved": (
            "" if result.send_resolved is None else int(result.send_resolved)
        ),
        "findings": len(result.findings),
        "codes": ",".join(finding.code for finding in result.findings),
        "probe_attempted": int(result.probe_attempted),
        "probe_status": "" if result.probe_status is None else result.probe_status,
        "probe_error": result.probe_error,
    }


def report_marker_lines(values: Mapping[str, Any]) -> list[str]:
    lines = [f"schema_version={PREFLIGHT_SCHEMA_VERSION}"]
    for key in MARKER_KEYS:
        if key == "schema_version" or key not in values:
            continue
        value = values[key]
        if value is None:
            continue
        lines.append(f"{key}={value}")
    return lines


def write_report_marker(path: str, values: Mapping[str, Any]) -> bool:
    """Atomically write the run summary. ``False`` when it cannot be written."""
    if not path:
        return False
    body = "\n".join(report_marker_lines(values)) + "\n"
    directory = os.path.dirname(os.path.abspath(path))
    temporary_path = None
    try:
        os.makedirs(directory, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=directory,
            prefix=".alert-relay-preflight-", suffix=".tmp", delete=False,
        ) as handle:
            temporary_path = handle.name
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
        temporary_path = None
    except OSError:
        return False
    finally:
        if temporary_path is not None and os.path.exists(temporary_path):
            os.unlink(temporary_path)
    return True


def read_report_marker(path: str) -> dict[str, str] | None:
    """Parse the run summary, or ``None`` when it is missing or unusable."""
    if not path:
        return None
    return read_task_status(Path(path))


PLACEHOLDER_MARKERS = (
    "example.invalid",
    "localhost",
    "127.0.0.1",
    "<",
    "replace_with",
    "change-me",
    "change_me",
)


def is_placeholder_url(url: str) -> bool:
    """Return whether a URL still contains a documented template marker."""
    lowered = url.lower()
    return any(marker in lowered for marker in PLACEHOLDER_MARKERS)
