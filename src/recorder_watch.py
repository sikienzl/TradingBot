"""Read-only freshness watch for the public market recorder.

The recorder on the cluster node is the single source for the dated training
snapshots, and it is the one data source in this system with no operator-visible
health signal: that node runs no exporter, no Prometheus and no trading timer, so
the ``trading_market_data_*`` rules in ``deploy/trading-alerts.yml`` are inert
there. The precedent for what that costs is documented in ``docs/MONITORING.md`` -
the public-paper container died on 2026-11-16 and stayed dead for four weeks while
its own daily report kept exiting 0.

This module closes that gap from the *outside*: an operator workstation probes the
recorder directory over read-only SSH (or against a local read-only copy) and
reports whether the recorder is still writing, whether every configured market is
still covered, and whether the disk can hold the next dated snapshot.

Contract:

* Nothing is installed on the recorder host. The probe is one POSIX shell payload
  fed to ``sh -s`` over SSH; it only reads, never writes, never restarts a unit
  and never contacts the exchange. Every file read is bounded by ``tail``, so a
  probe never streams a multi-hundred-megabyte CSV on the node.
* Every check fails closed. A missing directory, an unreadable marker, a market
  with no rows or an unknown disk is a finding, never a guess - a watch that
  cannot see the data must not report it as healthy.
* The result is published as a ``src.task_status`` marker, so the generic
  scheduled-task alert rules cover a watch that fails or never runs.
* The host is never hard-coded: it comes from ``--ssh-target`` or
  ``$TRADING_RECORDER_SSH_TARGET``, because
  ``scripts/check_deployment_config.py`` rejects a hard-coded address in the
  repository.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from .task_status import marker_lines, write_marker_file

# Mirrors ``src.public_market_recorder.DEFAULT_SYMBOLS``. Copied rather than
# imported on purpose: the recorder is a layer-2 module that pulls in ``ccxt`` at
# import time, and a watch must not need an exchange client to read a CSV.
# ``tests/test_recorder_watch.py`` pins the copy against the recorder.
DEFAULT_SYMBOLS: tuple[str, ...] = (
    "ADA/EUR",
    "ETH/EUR",
    "LINK/EUR",
    "NEAR/EUR",
    "SOL/EUR",
    "SUI/EUR",
)

SSH_TARGET_ENV = "TRADING_RECORDER_SSH_TARGET"
DATA_DIR_ENV = "TRADING_RECORDER_DATA_DIR"
REPORT_PATH_ENV = "TRADING_RECORDER_WATCH_REPORT"
NOTIFY_ENV = "TRADING_RECORDER_WATCH_NOTIFY"
DEFAULT_REPORT_PATH = "results/recorder_watch/latest_status.env"
DEFAULT_DATA_DIR = "data/market_observations"

# The recorder node only ever exposes the trading service account; the same rule
# ``scripts/check_deployment_config.py`` enforces for repository content.
REQUIRED_SSH_USER = "trading"

CANDLE_FILE = "candles_1m.csv"
TICKER_FILE = "tickers.csv"
STATUS_MARKER_FILE = "latest_status.env"

# Bounded reads. One recorder day is ``len(symbols) * 1440`` candle rows, far
# below the tail window, so the per-day counts stay exact while the probe never
# streams the whole history.
PROBE_TAIL_BYTES = 4 * 1024 * 1024
PROBE_TAIL_LINES = 240
PROBE_TIMEOUT_SECONDS = 60
SSH_CONNECT_TIMEOUT_SECONDS = 10

# Deliberately looser than ``scripts/audit_public_market_data.py`` (60 s / 180 s):
# that audit is an archival gate, this watch is a recurring alarm that has to
# survive a sleeping laptop, a VPN hop and a recorder restart.
MAX_STATUS_AGE_SECONDS = 900.0
MAX_CANDLE_AGE_SECONDS = 3600.0
MIN_DISK_FREE_BYTES = 5 * 1024 * 1024 * 1024
COVERAGE_RATIO = 0.9
CANDLE_MINUTES_PER_DAY = 1440

# Exit codes are stable, matching ``src.alert_relay_preflight``: 1 is an operator
# finding, 2 means the watch itself could not see the recorder.
EXIT_CLEAN = 0
EXIT_FINDINGS = 1
EXIT_PROBE_FAILED = 2

WATCH_SCHEMA_VERSION = 1

# POSIX awk guard for a real data row: the timestamp column must start with a
# four digit year. ``tail`` also returns the CSV header for a small file, and a
# header row must never be read as the newest observation.
CANDLE_ROW = r"$1 ~ /^[0-9][0-9][0-9][0-9]-/ && NF>1"

# Probe payload keys may carry a bracketed market key (``candle_last[ADA/EUR]``),
# so this pattern is wider than ``task_status.STATUS_LINE``.
PROBE_LINE = re.compile(r"^([A-Za-z][A-Za-z0-9_\[\]/.\-]*)=(.*)$")
UTC_TIMESTAMP = re.compile(
    r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:?\d\d)?$"
)
UTC_DATE = re.compile(r"^\d{4}-\d\d-\d\d$")

MARKER_KEYS: tuple[str, ...] = (
    "schema_version",
    "status",
    "reason",
    "exit_code",
    "started_unixtime",
    "finished_unixtime",
    "source",
    "data_dir",
    "ssh_target",
    "symbols_expected",
    "symbols_recent",
    "symbols_stale",
    "recorder_status_age_seconds",
    "candle_last_utc",
    "candle_age_seconds",
    "ticker_last_utc",
    "candle_rows_today",
    "candle_rows_yesterday",
    "candle_file_bytes",
    "ticker_file_bytes",
    "disk_free_bytes",
    "disk_total_bytes",
    "findings",
    "codes",
    "notified",
)


@dataclass(frozen=True)
class Finding:
    """One failed check: a stable code plus an operator-readable message."""

    code: str
    message: str


@dataclass(frozen=True)
class ProbeResult:
    """Raw outcome of one probe transport call."""

    ok: bool
    values: Mapping[str, str] = field(default_factory=dict)
    error: str = ""
    stderr: str = ""


@dataclass(frozen=True)
class WatchResult:
    """Outcome of one watch pass, ready to become a status marker."""

    source: str
    data_dir: str
    ssh_target: str
    values: Mapping[str, str] = field(default_factory=dict)
    findings: tuple[Finding, ...] = ()
    probe_error: str = ""
    notified: bool = False
    started: datetime = field(default_factory=lambda: datetime.now(UTC))
    finished: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def probe_failed(self) -> bool:
        return bool(self.probe_error)

    @property
    def exit_code(self) -> int:
        if self.probe_failed:
            return EXIT_PROBE_FAILED
        return EXIT_FINDINGS if self.findings else EXIT_CLEAN

    @property
    def status(self) -> str:
        if self.probe_failed:
            return "probe_failed"
        return "finding" if self.findings else "ok"


def resolve_ssh_target(raw: str | None = None) -> str:
    """Return the configured recorder host, or ``""`` for a local probe.

    A target without a user is prefixed with the trading service account; a
    target with any other user is rejected rather than guessed at. An explicit
    ``""`` means "probe locally" and never falls back to the environment.
    """
    value = (raw if raw is not None else os.environ.get(SSH_TARGET_ENV, "")).strip()
    if not value:
        return ""
    if "@" not in value:
        return f"{REQUIRED_SSH_USER}@{value}"
    user, _, host = value.rpartition("@")
    if user != REQUIRED_SSH_USER or not host:
        raise ValueError(
            f"SSH target must be {REQUIRED_SSH_USER}@<host>, not {value!r}"
        )
    return f"{user}@{host}"


def resolve_data_dir(raw: str | None = None) -> str:
    """Recorder data directory from the argument, the environment, or the default."""
    if raw is not None and raw.strip():
        return raw.strip()
    return os.environ.get(DATA_DIR_ENV, "").strip() or DEFAULT_DATA_DIR


def resolve_report_path(raw: str | None = None) -> str:
    """Report marker path from the argument, the environment, or the default."""
    if raw is not None and raw.strip():
        return raw.strip()
    return os.environ.get(REPORT_PATH_ENV, "").strip() or DEFAULT_REPORT_PATH


def notify_requested(raw: str | None = None) -> bool:
    """Desktop notification switch: argument wins, else the environment flag."""
    if raw is not None:
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return os.environ.get(NOTIFY_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def awk_date(value: str) -> str:
    """Quote a ``YYYY-MM-DD`` date as an awk string assignment.

    ``shlex.quote`` leaves a bare date unquoted, and an unquoted ``-v t=2027-01-17``
    is an arithmetic expression to awk, so the count would silently compare
    against ``2009`` instead of the intended UTC day.
    """
    if not UTC_DATE.match(value):
        raise ValueError(f"probe date must be YYYY-MM-DD, got {value!r}")
    return f"'{value}'"


def build_probe_script(
    data_dir: str,
    *,
    today: str,
    yesterday: str,
    tail_bytes: int = PROBE_TAIL_BYTES,
    tail_lines: int = PROBE_TAIL_LINES,
) -> str:
    """Build the read-only POSIX shell payload fed to ``sh -s``.

    Only ``date``, ``sed``, ``tail``, ``awk``, ``stat`` and ``df`` are used, and
    every file read is bounded by ``tail``. Both UTC dates are supplied by the
    caller so the payload needs no GNU ``date -d`` extension on the node.
    """
    directory = shlex.quote(data_dir)
    candle = shlex.quote(f"{data_dir}/{CANDLE_FILE}")
    ticker = shlex.quote(f"{data_dir}/{TICKER_FILE}")
    marker = shlex.quote(f"{data_dir}/{STATUS_MARKER_FILE}")
    quoted_today = awk_date(today)
    quoted_yesterday = awk_date(yesterday)
    return (
        "printf 'probe_utc=%s\\n' \"$(date -u +%Y-%m-%dT%H:%M:%SZ)\"\n"
        f"if [ -d {directory} ]; then printf 'data_dir_present=1\\n';"
        " else printf 'data_dir_present=0\\n'; fi\n"
        f"if [ -f {marker} ]; then printf 'status_marker=1\\n';"
        f" sed 's/^/rec_/g' {marker}\n"
        "else printf 'status_marker=0\\n'; fi\n"
        f"if [ -f {candle} ]; then\n"
        f"  printf 'candle_file_present=1\\ncandle_file_bytes=%s\\n'"
        f" \"$(stat -c %s {candle})\"\n"
        f"  tail -n 1 {candle}"
        f" | awk -F, '{CANDLE_ROW}{{print \"candle_last_utc=\"$1}}'\n"
        f"  tail -n {int(tail_lines)} {candle}"
        f" | awk -F, '{CANDLE_ROW}{{if (!($2 in m) || $1>m[$2]) m[$2]=$1}}"
        " END{for (k in m) printf \"candle_last[%s]=%s\\n\", k, m[k]}'\n"
        f"  tail -c {int(tail_bytes)} {candle} | tail -n +2"
        f" | awk -F, -v t={quoted_today} -v y={quoted_yesterday}"
        " 'substr($1,1,10)==t{a++} substr($1,1,10)==y{b++}"
        " END{printf \"candle_rows_today=%d\\ncandle_rows_yesterday=%d\\n\","
        " a+0, b+0}'\n"
        "else printf 'candle_file_present=0\\n'; fi\n"
        f"if [ -f {ticker} ]; then\n"
        f"  printf 'ticker_file_present=1\\nticker_file_bytes=%s\\n'"
        f" \"$(stat -c %s {ticker})\"\n"
        f"  tail -n 1 {ticker}"
        f" | awk -F, '{CANDLE_ROW}{{print \"ticker_last_utc=\"$1}}'\n"
        "else printf 'ticker_file_present=0\\n'; fi\n"
        f"df -k -P {directory} 2>/dev/null"
        " | awk 'NR==2{printf \"disk_free_bytes=%d\\ndisk_total_bytes=%d\\n\","
        " $4*1024, $2*1024}'\n"
        "printf 'probe_done=1\\n'\n"
    )


def parse_probe_output(text: str) -> dict[str, str]:
    """Parse probe payload lines, ignoring anything malformed."""
    values: dict[str, str] = {}
    for line in text.splitlines():
        match = PROBE_LINE.match(line.strip())
        if match:
            values[match.group(1)] = match.group(2).strip()
    return values


def ssh_argv(target: str) -> list[str]:
    """SSH argv for a read-only probe. The payload travels on stdin only."""
    return [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={SSH_CONNECT_TIMEOUT_SECONDS}",
        "-o",
        f"ServerAliveInterval={SSH_CONNECT_TIMEOUT_SECONDS}",
        target,
        "sh -s",
    ]


def run_probe(
    data_dir: str,
    *,
    ssh_target: str = "",
    now: datetime | None = None,
    tail_bytes: int = PROBE_TAIL_BYTES,
    tail_lines: int = PROBE_TAIL_LINES,
    timeout: int = PROBE_TIMEOUT_SECONDS,
    run: Callable[..., object] = subprocess.run,
) -> ProbeResult:
    """Run the probe payload locally or over SSH and parse its payload."""
    reference = now or datetime.now(UTC)
    script = build_probe_script(
        data_dir,
        today=reference.strftime("%Y-%m-%d"),
        yesterday=(reference - timedelta(days=1)).strftime("%Y-%m-%d"),
        tail_bytes=tail_bytes,
        tail_lines=tail_lines,
    )
    argv = ssh_argv(ssh_target) if ssh_target else ["/bin/sh", "-s"]
    try:
        completed = run(  # type: ignore[operator]
            argv,
            input=script,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return ProbeResult(ok=False, error=f"probe could not run: {exc}")
    stdout = str(getattr(completed, "stdout", "") or "")
    stderr = str(getattr(completed, "stderr", "") or "")
    return_code = int(getattr(completed, "returncode", 1) or 0)
    values = parse_probe_output(stdout)
    if return_code != 0:
        reason = (stderr or stdout or f"probe exited {return_code}").strip()
        return ProbeResult(ok=False, values=values, error=reason[:400], stderr=stderr)
    if values.get("probe_done") != "1":
        return ProbeResult(
            ok=False,
            values=values,
            error="probe output ended before completion",
            stderr=stderr,
        )
    return ProbeResult(ok=True, values=values, stderr=stderr)


def _parse_utc(value: str) -> datetime | None:
    """Parse an explicit UTC ISO timestamp, or ``None`` when unusable."""
    raw = value.strip()
    if not raw or not UTC_TIMESTAMP.match(raw):
        return None
    try:
        stamp = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        return None
    return stamp.astimezone(UTC)


def _age_seconds(stamp: datetime | None, now: datetime) -> float | None:
    if stamp is None:
        return None
    return max(0.0, (now - stamp).total_seconds())


def _as_int(value: object) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _as_float(value: object) -> float | None:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def expected_rows_per_day(symbols: Sequence[str]) -> int:
    """Candle rows a fully healthy recorder writes in one UTC day."""
    return len(tuple(symbols)) * CANDLE_MINUTES_PER_DAY


def coverage_floor(symbols: Sequence[str], ratio: float = COVERAGE_RATIO) -> int:
    """Coverage floor for one full UTC day, allowing a small margin."""
    return int(expected_rows_per_day(symbols) * ratio)


def _recent_symbols(values: Mapping[str, str]) -> dict[str, str]:
    """Per-market newest candle timestamp from the bounded tail."""
    return {
        key[len("candle_last[") : -1]: value
        for key, value in values.items()
        if key.startswith("candle_last[") and key.endswith("]")
    }


def _stale_symbols(values: Mapping[str, str], now: datetime, max_age: float) -> list[str]:
    """Markets whose newest candle in the tail is older than ``max_age``."""
    stale: list[str] = []
    for symbol, stamp_text in _recent_symbols(values).items():
        age = _age_seconds(_parse_utc(stamp_text), now)
        if age is not None and age > max_age:
            stale.append(symbol)
    return sorted(stale)


def _marker_findings(
    values: Mapping[str, str], now: datetime, max_status_age: float
) -> list[Finding]:
    """The recorder's own status marker: present, fresh and exit 0."""
    if values.get("status_marker") != "1":
        return [
            Finding(
                "status_marker_missing",
                f"{STATUS_MARKER_FILE} is absent, so the recorder never wrote a "
                "status marker in this data directory",
            )
        ]
    finished = _as_float(values.get("rec_finished_unixtime"))
    if finished is None or finished <= 0:
        return [
            Finding(
                "status_marker_unparseable",
                f"{STATUS_MARKER_FILE} has no usable finished_unixtime",
            )
        ]
    findings: list[Finding] = []
    age = max(0.0, (now - datetime.fromtimestamp(finished, UTC)).total_seconds())
    if age > max_status_age:
        findings.append(
            Finding(
                "status_marker_stale",
                f"recorder status marker is {age:.0f}s old, over "
                f"{max_status_age:.0f}s - the recorder process is not writing",
            )
        )
    exit_code = _as_int(values.get("rec_exit_code"))
    if exit_code not in (0, None):
        findings.append(
            Finding(
                "status_marker_exit_nonzero",
                f"recorder status marker reports exit_code={exit_code}",
            )
        )
    return findings


def _candle_findings(
    values: Mapping[str, str],
    now: datetime,
    symbols: Sequence[str],
    max_candle_age: float,
) -> list[Finding]:
    """Candle file presence, freshness and per-market coverage."""
    if values.get("candle_file_present") != "1":
        return [
            Finding(
                "candle_file_missing",
                f"{CANDLE_FILE} is absent, so no candle history can be audited",
            )
        ]
    findings: list[Finding] = []
    age = _age_seconds(_parse_utc(values.get("candle_last_utc", "")), now)
    if age is None:
        findings.append(
            Finding(
                "candle_last_unparseable",
                f"newest candle in {CANDLE_FILE} has no usable timestamp",
            )
        )
    elif age > max_candle_age:
        findings.append(
            Finding(
                "candle_stale",
                f"newest candle is {age:.0f}s old, over {max_candle_age:.0f}s",
            )
        )
    recent = _recent_symbols(values)
    missing = [symbol for symbol in symbols if symbol not in recent]
    if missing:
        findings.append(
            Finding(
                "symbol_not_recording",
                f"{', '.join(missing)} produced no candle in the last "
                f"{PROBE_TAIL_LINES} rows of {CANDLE_FILE}",
            )
        )
    stale = _stale_symbols(values, now, max_candle_age)
    if stale:
        findings.append(
            Finding(
                "symbol_candle_stale",
                f"{', '.join(stale)} has a candle older than {max_candle_age:.0f}s",
            )
        )
    return findings


def _coverage_findings(values: Mapping[str, str], floor: int) -> list[Finding]:
    """Per-day candle counts - the metric that decides a snapshot is usable."""
    today = _as_int(values.get("candle_rows_today"))
    yesterday = _as_int(values.get("candle_rows_yesterday"))
    if today is None or yesterday is None:
        return [
            Finding(
                "coverage_unavailable",
                f"{CANDLE_FILE} carries no per-day row counts, so coverage "
                "cannot be confirmed",
            )
        ]
    findings: list[Finding] = []
    if yesterday == 0:
        findings.append(
            Finding(
                "coverage_missing_yesterday",
                "no candle rows were written on the previous full UTC day - the "
                "recorder was down for a whole day",
            )
        )
    elif yesterday < floor:
        findings.append(
            Finding(
                "coverage_low_yesterday",
                f"previous UTC day has {yesterday} candle rows, below the "
                f"{floor} expected for a full day",
            )
        )
    if today == 0:
        findings.append(
            Finding(
                "coverage_missing_today",
                "no candle rows were written on the current UTC day",
            )
        )
    return findings


def _storage_findings(values: Mapping[str, str], min_disk_free: int) -> list[Finding]:
    """Disk headroom for the next dated snapshot."""
    free = _as_int(values.get("disk_free_bytes"))
    if free is None:
        return [
            Finding(
                "disk_unknown",
                "the recorder data directory reports no free space, so the next "
                "snapshot cannot be confirmed to fit",
            )
        ]
    if free < min_disk_free:
        return [
            Finding(
                "disk_free_low",
                f"{free} bytes free under the recorder data directory, below "
                f"{min_disk_free}",
            )
        ]
    return []


def evaluate_probe(
    probe: ProbeResult,
    *,
    symbols: Sequence[str] = DEFAULT_SYMBOLS,
    now: datetime | None = None,
    max_status_age: float = MAX_STATUS_AGE_SECONDS,
    max_candle_age: float = MAX_CANDLE_AGE_SECONDS,
    min_rows: int | None = None,
    min_disk_free: int = MIN_DISK_FREE_BYTES,
) -> tuple[Finding, ...]:
    """Turn probe payload values into findings. Absent evidence is a finding."""
    reference = now or datetime.now(UTC)
    values = probe.values
    if values.get("data_dir_present") != "1":
        return (
            Finding(
                "data_dir_missing",
                "the recorder data directory does not exist or is not readable",
            ),
        )
    findings = _marker_findings(values, reference, max_status_age)
    findings.extend(_candle_findings(values, reference, symbols, max_candle_age))
    floor = coverage_floor(symbols) if min_rows is None else min_rows
    findings.extend(_coverage_findings(values, floor))
    findings.extend(_storage_findings(values, min_disk_free))
    return tuple(findings)


def _derived_values(
    probe: ProbeResult, symbols: Sequence[str], now: datetime
) -> dict[str, str]:
    """Marker-friendly counters derived from the raw probe payload."""
    values = dict(probe.values)
    recent = _recent_symbols(values)
    candle_age = _age_seconds(_parse_utc(values.get("candle_last_utc", "")), now)
    marker_time = _as_float(values.get("rec_finished_unixtime"))
    marker_age = (
        max(0.0, (now - datetime.fromtimestamp(marker_time, UTC)).total_seconds())
        if marker_time is not None and marker_time > 0
        else None
    )
    values["symbols_expected"] = str(len(tuple(symbols)))
    values["symbols_recent"] = str(len(recent))
    values["symbols_stale"] = ",".join(_stale_symbols(values, now, MAX_CANDLE_AGE_SECONDS))
    values["candle_age_seconds"] = "" if candle_age is None else f"{candle_age:.0f}"
    values["recorder_status_age_seconds"] = (
        "" if marker_age is None else f"{marker_age:.0f}"
    )
    return values


def marker_values(result: WatchResult) -> dict[str, object]:
    """Marker payload for one watch pass, shell-readable and label-safe."""
    values = result.values
    codes = ",".join(finding.code for finding in result.findings)
    if codes:
        reason = codes
    elif result.probe_failed:
        reason = (result.probe_error or "probe failed").replace(";", ",").replace(
            " ", "_"
        )
    else:
        # A clean pass must not read as a probe failure: this marker is the only
        # record that the watch ran, and 'probe_failed' next to status=ok sends
        # an operator chasing a healthy feed down the wrong path.
        reason = "ok"
    return {
        "schema_version": WATCH_SCHEMA_VERSION,
        "status": result.status,
        "reason": reason,
        "exit_code": result.exit_code,
        "started_unixtime": int(result.started.timestamp()),
        "finished_unixtime": int(result.finished.timestamp()),
        "source": result.source,
        "data_dir": result.data_dir,
        "ssh_target": result.ssh_target or "local",
        "symbols_expected": values.get("symbols_expected", ""),
        "symbols_recent": values.get("symbols_recent", ""),
        "symbols_stale": values.get("symbols_stale", ""),
        "recorder_status_age_seconds": values.get("recorder_status_age_seconds", ""),
        "candle_last_utc": values.get("candle_last_utc", ""),
        "candle_age_seconds": values.get("candle_age_seconds", ""),
        "ticker_last_utc": values.get("ticker_last_utc", ""),
        "candle_rows_today": values.get("candle_rows_today", ""),
        "candle_rows_yesterday": values.get("candle_rows_yesterday", ""),
        "candle_file_bytes": values.get("candle_file_bytes", ""),
        "ticker_file_bytes": values.get("ticker_file_bytes", ""),
        "disk_free_bytes": values.get("disk_free_bytes", ""),
        "disk_total_bytes": values.get("disk_total_bytes", ""),
        "findings": len(result.findings),
        "codes": codes,
        "notified": int(result.notified),
    }


def write_report_marker(result: WatchResult, report_file: str) -> bool:
    """Atomically write the ``src.task_status`` marker for one watch pass."""
    if not report_file:
        return False
    lines = marker_lines(WATCH_SCHEMA_VERSION, MARKER_KEYS, marker_values(result))
    return write_marker_file(report_file, "\n".join(lines), "recorder_watch_")


def notification_text(result: WatchResult) -> tuple[str, str]:
    """Desktop notification title and body for one watch pass."""
    title = "Market recorder watch"
    if result.probe_error:
        body = f"probe failed: {result.probe_error}"
    else:
        codes = ", ".join(finding.code for finding in result.findings)
        body = f"{len(result.findings)} finding(s): {codes}"
    return title, body[:500]


def send_desktop_notification(
    result: WatchResult, *, run: Callable[..., object] = subprocess.run
) -> bool:
    """Raise a local desktop alert. Never runs on the recorder host."""
    sender = shutil.which("notify-send")
    if sender is None:
        return False
    title, body = notification_text(result)
    try:
        completed = run(  # type: ignore[operator]
            [sender, "-u", "critical", title, body],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return int(getattr(completed, "returncode", 1) or 0) == 0


def watch_recorder(
    *,
    data_dir: str,
    ssh_target: str = "",
    symbols: Sequence[str] = DEFAULT_SYMBOLS,
    max_status_age: float = MAX_STATUS_AGE_SECONDS,
    max_candle_age: float = MAX_CANDLE_AGE_SECONDS,
    min_rows: int | None = None,
    min_disk_free: int = MIN_DISK_FREE_BYTES,
    notify: bool = False,
    now: datetime | None = None,
    run: Callable[..., object] = subprocess.run,
) -> WatchResult:
    """Run one watch pass. Read-only on both sides, nothing installed remotely."""
    started = now or datetime.now(UTC)
    target = resolve_ssh_target(ssh_target)
    probe = run_probe(data_dir, ssh_target=target, now=started, run=run)
    findings: tuple[Finding, ...] = ()
    if probe.ok:
        findings = evaluate_probe(
            probe,
            symbols=symbols,
            now=started,
            max_status_age=max_status_age,
            max_candle_age=max_candle_age,
            min_rows=min_rows,
            min_disk_free=min_disk_free,
        )
    result = WatchResult(
        source="ssh" if target else "local",
        data_dir=data_dir,
        ssh_target=target,
        values=_derived_values(probe, symbols, started),
        findings=findings,
        probe_error=probe.error,
        started=started,
        finished=datetime.now(UTC),
    )
    if notify and result.exit_code != EXIT_CLEAN:
        result = replace(result, notified=send_desktop_notification(result, run=run))
    return result
