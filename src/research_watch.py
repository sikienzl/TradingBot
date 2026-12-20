"""Read-only freshness watch for the research/news signal the bot consumes.

The external-influence path in this repository is only as good as the file it
reads: ``scripts/fetch_research_signal.py`` writes
``data/research_signal_latest.json`` and appends every scored headline to the
append-only store ``data/research_news_items.jsonl``. Nothing in the inspected
deployments runs that fetcher - there is no ``research-signal`` unit, no timer,
no cron and no fetch log on the recorder node - so the only signal on disk was a
Fear & Greed snapshot dated 2026-05-02 while the news store did not exist at
all. A stale signal is not neutral either: ``src.news_veto`` fails closed, so an
operator who turns the veto on against that state blocks every BUY.

This module answers the question from the outside, the same way
:mod:`src.recorder_watch` answers it for the market recorder: is the research
signal fresh, is it well formed, and is the per-item news store actually
accumulating? It can probe the operator workstation checkout locally or the
deployment directory on a remote host over read-only SSH.

Contract:

* Nothing is installed on a remote host. The probe is one POSIX shell payload fed
  to ``sh -s`` over SSH; it only reads, never writes, never enables a unit and
  never contacts a provider API. Every file read is bounded by ``head``/``tail``.
* Every check fails closed. A missing file, an unparseable timestamp, an empty
  store or an unknown disk is a finding, never a clean report.
* The result is published as a ``src.task_status`` marker, so the generic
  scheduled-task alert rules cover a watch that fails or never runs.
* No host is hard-coded: it comes from ``--ssh-target`` or
  ``$TRADING_RESEARCH_SSH_TARGET``, because
  ``scripts/check_deployment_config.py`` rejects a hard-coded address.
* The watch never fetches. Reading the signal must not depend on the component
  whose freshness is in question.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from .task_status import marker_lines, write_marker_file

SSH_TARGET_ENV = "TRADING_RESEARCH_SSH_TARGET"
SIGNAL_PATH_ENV = "TRADING_RESEARCH_SIGNAL_PATH"
NEWS_STORE_PATH_ENV = "TRADING_RESEARCH_NEWS_STORE_PATH"
REPORT_PATH_ENV = "TRADING_RESEARCH_WATCH_REPORT"
NOTIFY_ENV = "TRADING_RESEARCH_WATCH_NOTIFY"

DEFAULT_SIGNAL_PATH = "data/research_signal_latest.json"
DEFAULT_NEWS_STORE_PATH = "data/research_news_items.jsonl"
DEFAULT_REPORT_PATH = "results/research_watch/latest_status.env"

# Mirrors ``src.news_item_store.DEFAULT_NEWS_ITEM_STORE_PATH`` rather than
# importing it: the store module pulls in ``fcntl`` and a JSONL reader, and a
# watch must stay a stdlib-only probe of bytes on disk.
# ``tests/test_research_watch.py`` pins the copy against the store module.

# The deployment account is the only account any host exposes; the same rule
# ``scripts/check_deployment_config.py`` enforces for repository content.
REQUIRED_SSH_USER = "trading"

# Bounded reads. The canonical signal is a few tens of kilobytes even with a
# full news payload, and the store is read as its last line only.
PROBE_READ_BYTES = 64 * 1024
PROBE_TAIL_LINES = 1
PROBE_TIMEOUT_SECONDS = 60
SSH_CONNECT_TIMEOUT_SECONDS = 10

# Deliberately aligned with ``AUTORESEARCH_MAX_AGE_MINUTES=180``: that is the age
# at which the bot stops trusting the signal, so a watch that alarms later than
# that is useless. The fetcher is hourly, so one missed hour is not a finding.
MAX_SIGNAL_AGE_SECONDS = 3 * 3600.0
MAX_STORE_AGE_SECONDS = 3 * 3600.0
MIN_STORE_RECORDS = 1
MIN_DISK_FREE_BYTES = 1024 * 1024 * 1024

VALID_MARKET_REGIMES: tuple[str, ...] = ("bull", "bear", "sideways")

# Exit codes are stable, matching ``src.recorder_watch``: 1 is an operator
# finding, 2 means the watch itself could not see the files.
EXIT_CLEAN = 0
EXIT_FINDINGS = 1
EXIT_PROBE_FAILED = 2

WATCH_SCHEMA_VERSION = 1

PROBE_LINE = re.compile(r"^([A-Za-z][A-Za-z0-9_\[\]/.\-]*)=(.*)$")
UTC_TIMESTAMP = re.compile(
    r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:?\d\d)?$"
)
NUMBER = re.compile(r"^-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?$")

# Top-level keys of the canonical payload. ``json.dump`` keeps insertion order,
# so the first match is the top-level value; ``source_details.providers.*`` and
# every news item repeat the same key names deeper down and must not win.
JSON_STRING_FIELD = (
    "sed -n 's/^[[:space:]]*\"{key}\":[[:space:]]*\"\\([^\"]*\\)\".*/\\1/p'"
    " | head -n 1"
)
JSON_NUMBER_FIELD = (
    "sed -n 's/^[[:space:]]*\"{key}\":[[:space:]]*"
    "\\(-\\{{0,1\\}}[0-9][0-9.eE+-]*\\).*/\\1/p' | head -n 1"
)

MARKER_KEYS: tuple[str, ...] = (
    "schema_version",
    "status",
    "reason",
    "exit_code",
    "started_unixtime",
    "finished_unixtime",
    "source",
    "ssh_target",
    "signal_path",
    "news_store_path",
    "signal_present",
    "signal_bytes",
    "signal_age_seconds",
    "signal_timestamp_utc",
    "signal_sentiment_score",
    "signal_confidence",
    "signal_risk_score",
    "signal_market_regime",
    "news_store_present",
    "news_store_bytes",
    "news_store_records",
    "news_store_newest_fetched_at",
    "news_store_age_seconds",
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
    signal_path: str
    news_store_path: str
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
    """Configured research host, or ``""`` for a local probe.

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


def _resolved_path(raw: str | None, env_key: str, default: str) -> str:
    if raw is not None and raw.strip():
        return raw.strip()
    return os.environ.get(env_key, "").strip() or default


def resolve_signal_path(raw: str | None = None) -> str:
    """Canonical research signal file to probe."""
    return _resolved_path(raw, SIGNAL_PATH_ENV, DEFAULT_SIGNAL_PATH)


def resolve_news_store_path(raw: str | None = None) -> str:
    """Append-only news item store to probe."""
    return _resolved_path(raw, NEWS_STORE_PATH_ENV, DEFAULT_NEWS_STORE_PATH)


def resolve_report_path(raw: str | None = None) -> str:
    """Report marker path from the argument, the environment, or the default."""
    return _resolved_path(raw, REPORT_PATH_ENV, DEFAULT_REPORT_PATH)


def notify_requested(raw: str | None = None) -> bool:
    """Desktop notification switch: argument wins, else the environment flag."""
    if raw is not None:
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return os.environ.get(NOTIFY_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def _string_field(
    path: str, json_key: str, out_key: str, read_bytes: int
) -> str:
    return (
        f"head -c {int(read_bytes)} {shlex.quote(path)}"
        f" | {JSON_STRING_FIELD.format(key=json_key)}"
        f" | sed 's/^/{out_key}=/'\n"
    )


def _number_field(
    path: str, json_key: str, out_key: str, read_bytes: int
) -> str:
    return (
        f"head -c {int(read_bytes)} {shlex.quote(path)}"
        f" | {JSON_NUMBER_FIELD.format(key=json_key)}"
        f" | sed 's/^/{out_key}=/'\n"
    )


def build_probe_script(
    signal_path: str,
    news_store_path: str,
    *,
    read_bytes: int = PROBE_READ_BYTES,
    tail_lines: int = PROBE_TAIL_LINES,
) -> str:
    """Build the read-only POSIX shell payload fed to ``sh -s``.

    Only ``date``, ``stat``, ``head``, ``tail``, ``sed``, ``wc``, ``tr`` and
    ``df`` are used, and every file read is bounded. The payload never parses
    JSON with a interpreter - it extracts the top-level scalar keys textually -
    so a probe needs nothing installed on the remote host.
    """
    signal = shlex.quote(signal_path)
    store = shlex.quote(news_store_path)
    parent = shlex.quote(os.path.dirname(os.path.abspath(signal_path)) or ".")
    fields = (
        _string_field(signal_path, "timestamp_utc", "signal_timestamp_utc", read_bytes)
        + _number_field(
            signal_path, "sentiment_score", "signal_sentiment_score", read_bytes
        )
        + _number_field(signal_path, "confidence", "signal_confidence", read_bytes)
        + _number_field(signal_path, "risk_score", "signal_risk_score", read_bytes)
        + _string_field(
            signal_path, "market_regime", "signal_market_regime", read_bytes
        )
    )
    return (
        "printf 'probe_utc=%s\\n' \"$(date -u +%Y-%m-%dT%H:%M:%SZ)\"\n"
        f"if [ -f {signal} ]; then\n"
        f"  printf 'signal_present=1\\nsignal_bytes=%s\\n'"
        f" \"$(stat -c %s {signal})\"\n"
        f"  printf 'signal_mtime_unixtime=%s\\n' \"$(stat -c %Y {signal})\"\n"
        + fields
        + "else printf 'signal_present=0\\n'; fi\n"
        f"if [ -f {store} ]; then\n"
        f"  printf 'news_store_present=1\\nnews_store_bytes=%s\\n'"
        f" \"$(stat -c %s {store})\"\n"
        f"  printf 'news_store_records=%s\\n'"
        f" \"$(wc -l < {store} | tr -d ' ')\"\n"
        f"  tail -n {int(tail_lines)} {store}"
        " | sed -n 's/.*\"fetched_at\":[[:space:]]*\"\\([^\"]*\\)\".*/\\1/p'"
        " | head -n 1 | sed 's/^/news_store_newest_fetched_at=/'\n"
        "else printf 'news_store_present=0\\n'; fi\n"
        f"df -k -P {parent} 2>/dev/null"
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
    signal_path: str,
    news_store_path: str,
    *,
    ssh_target: str = "",
    timeout: int = PROBE_TIMEOUT_SECONDS,
    run: Callable[..., object] = subprocess.run,
) -> ProbeResult:
    """Run the probe payload locally or over SSH and parse its payload."""
    script = build_probe_script(signal_path, news_store_path)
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


def _formatted_age(age: float | None) -> str:
    return "" if age is None else f"{age:.0f}"


def _signal_findings(
    values: Mapping[str, str], now: datetime, max_signal_age: float
) -> list[Finding]:
    """The canonical signal file: present, well formed and inside the age bound."""
    if values.get("signal_present") != "1":
        return [
            Finding(
                "signal_missing",
                f"{DEFAULT_SIGNAL_PATH} is absent, so the bot and the news veto "
                "have no external-influence input at all",
            )
        ]
    findings: list[Finding] = []
    stamp = _parse_utc(values.get("signal_timestamp_utc", ""))
    if stamp is None:
        findings.append(
            Finding(
                "signal_timestamp_unparseable",
                "the research signal has no usable top-level timestamp_utc, so "
                "its age cannot be established",
            )
        )
    else:
        if stamp > now + timedelta(minutes=5):
            findings.append(
                Finding(
                    "signal_timestamp_in_future",
                    f"the research signal claims timestamp_utc="
                    f"{values.get('signal_timestamp_utc', '')}, which is in the "
                    "future - the producer clock or the payload is wrong",
                )
            )
        else:
            age = _age_seconds(stamp, now)
            if age is not None and age > max_signal_age:
                findings.append(
                    Finding(
                        "signal_stale",
                        f"the research signal is {age / 3600.0:.1f}h old, over "
                        f"{max_signal_age / 3600.0:.1f}h - the bot treats it as "
                        "unusable and the news veto fails closed on it",
                    )
                )
    for key, label in (
        ("signal_sentiment_score", "sentiment_score"),
        ("signal_confidence", "confidence"),
        ("signal_risk_score", "risk_score"),
    ):
        raw = values.get(key, "")
        if not NUMBER.match(raw):
            findings.append(
                Finding(
                    f"signal_{label}_unusable",
                    f"the research signal top-level {label} is {raw!r}, not a "
                    "number",
                )
            )
    regime = values.get("signal_market_regime", "")
    if regime not in VALID_MARKET_REGIMES:
        findings.append(
            Finding(
                "signal_market_regime_unusable",
                f"the research signal market_regime is {regime!r}, expected one "
                f"of {', '.join(VALID_MARKET_REGIMES)}",
            )
        )
    return findings


def _store_findings(
    values: Mapping[str, str], now: datetime, max_store_age: float, min_records: int
) -> list[Finding]:
    """The per-item news store: present, non-empty and still accumulating."""
    if values.get("news_store_present") != "1":
        return [
            Finding(
                "news_store_missing",
                f"{DEFAULT_NEWS_STORE_PATH} is absent, so no news headline "
                "history exists to replay or to feed the news veto - the veto "
                "answers no_fresh_news and blocks every BUY",
            )
        ]
    findings: list[Finding] = []
    records = _as_int(values.get("news_store_records"))
    if records is None:
        findings.append(
            Finding(
                "news_store_unreadable",
                "the news item store exists but reports no line count",
            )
        )
    elif records < min_records:
        findings.append(
            Finding(
                "news_store_empty",
                "the news item store holds no record, so the news provider has "
                "never appended a scored headline",
            )
        )
    newest = _parse_utc(values.get("news_store_newest_fetched_at", ""))
    if newest is None:
        findings.append(
            Finding(
                "news_store_newest_unparseable",
                "the last record of the news item store has no usable "
                "fetched_at, so store freshness cannot be established",
            )
        )
    else:
        age = _age_seconds(newest, now)
        if age is not None and age > max_store_age:
            findings.append(
                Finding(
                    "news_store_stale",
                    f"the newest news record was fetched {age / 3600.0:.1f}h ago, "
                    f"over {max_store_age / 3600.0:.1f}h - the fetcher is not "
                    "running, so the history a backtest needs is not growing",
                )
            )
    return findings


def _storage_findings(values: Mapping[str, str], min_disk_free: int) -> list[Finding]:
    """Disk headroom for the signal and the growing news store."""
    free = _as_int(values.get("disk_free_bytes"))
    if free is None:
        return [
            Finding(
                "disk_unknown",
                "the research signal directory reports no free space, so the "
                "next fetch cannot be confirmed to fit",
            )
        ]
    if free < min_disk_free:
        return [
            Finding(
                "disk_free_low",
                f"{free} bytes free in the research signal directory, below "
                f"{min_disk_free}",
            )
        ]
    return []


def evaluate_probe(
    probe: ProbeResult,
    *,
    now: datetime | None = None,
    max_signal_age: float = MAX_SIGNAL_AGE_SECONDS,
    max_store_age: float = MAX_STORE_AGE_SECONDS,
    min_records: int = MIN_STORE_RECORDS,
    min_disk_free: int = MIN_DISK_FREE_BYTES,
) -> tuple[Finding, ...]:
    """Turn probe payload values into findings. Absent evidence is a finding."""
    reference = now or datetime.now(UTC)
    values = probe.values
    findings = _signal_findings(values, reference, max_signal_age)
    findings.extend(_store_findings(values, reference, max_store_age, min_records))
    findings.extend(_storage_findings(values, min_disk_free))
    return tuple(findings)


def _derived_values(probe: ProbeResult, now: datetime) -> dict[str, str]:
    """Marker-friendly ages derived from the raw probe payload."""
    values = dict(probe.values)
    signal_age = _age_seconds(_parse_utc(values.get("signal_timestamp_utc", "")), now)
    store_age = _age_seconds(
        _parse_utc(values.get("news_store_newest_fetched_at", "")), now
    )
    values["signal_age_seconds"] = _formatted_age(signal_age)
    values["news_store_age_seconds"] = _formatted_age(store_age)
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
        "ssh_target": result.ssh_target or "local",
        "signal_path": result.signal_path,
        "news_store_path": result.news_store_path,
        "signal_present": values.get("signal_present", ""),
        "signal_bytes": values.get("signal_bytes", ""),
        "signal_age_seconds": values.get("signal_age_seconds", ""),
        "signal_timestamp_utc": values.get("signal_timestamp_utc", ""),
        "signal_sentiment_score": values.get("signal_sentiment_score", ""),
        "signal_confidence": values.get("signal_confidence", ""),
        "signal_risk_score": values.get("signal_risk_score", ""),
        "signal_market_regime": values.get("signal_market_regime", ""),
        "news_store_present": values.get("news_store_present", ""),
        "news_store_bytes": values.get("news_store_bytes", ""),
        "news_store_records": values.get("news_store_records", ""),
        "news_store_newest_fetched_at": values.get(
            "news_store_newest_fetched_at", ""
        ),
        "news_store_age_seconds": values.get("news_store_age_seconds", ""),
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
    return write_marker_file(report_file, "\n".join(lines), "research_watch_")


def notification_text(result: WatchResult) -> tuple[str, str]:
    """Desktop notification title and body for one watch pass."""
    title = "Research signal watch"
    if result.probe_error:
        body = f"probe failed: {result.probe_error}"
    else:
        codes = ", ".join(finding.code for finding in result.findings)
        body = f"{len(result.findings)} finding(s): {codes}"
    return title, body[:500]


def send_desktop_notification(
    result: WatchResult, *, run: Callable[..., object] = subprocess.run
) -> bool:
    """Raise a local desktop alert. Never runs on a probed host."""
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


def watch_research_signal(
    *,
    signal_path: str,
    news_store_path: str,
    ssh_target: str = "",
    max_signal_age: float = MAX_SIGNAL_AGE_SECONDS,
    max_store_age: float = MAX_STORE_AGE_SECONDS,
    min_records: int = MIN_STORE_RECORDS,
    min_disk_free: int = MIN_DISK_FREE_BYTES,
    notify: bool = False,
    now: datetime | None = None,
    run: Callable[..., object] = subprocess.run,
) -> WatchResult:
    """Run one watch pass. Read-only on both sides, nothing installed remotely."""
    started = now or datetime.now(UTC)
    target = resolve_ssh_target(ssh_target)
    probe = run_probe(signal_path, news_store_path, ssh_target=target, run=run)
    findings: tuple[Finding, ...] = ()
    if probe.ok:
        findings = evaluate_probe(
            probe,
            now=started,
            max_signal_age=max_signal_age,
            max_store_age=max_store_age,
            min_records=min_records,
            min_disk_free=min_disk_free,
        )
    result = WatchResult(
        source="ssh" if target else "local",
        signal_path=signal_path,
        news_store_path=news_store_path,
        ssh_target=target,
        values=_derived_values(probe, started),
        findings=findings,
        probe_error=probe.error,
        started=started,
        finished=datetime.now(UTC),
    )
    if notify and result.exit_code != EXIT_CLEAN:
        result = replace(result, notified=send_desktop_notification(result, run=run))
    return result
