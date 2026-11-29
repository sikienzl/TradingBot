"""Append-only history of fill reconciliation passes.

``src.fill_reconciliation`` publishes exactly one pass at a time:
``results/fill_reconciliation/latest_status.env`` (and ``.json``) are overwritten
by every run of ``deploy/fill-reconciliation.timer``. That is enough for the
alerts, which only ask "is the newest pass clean?", but it throws the record away
the moment the next pass lands. Two operator questions cannot be answered with a
single marker:

* when did the mismatch appear, and how many passes in a row have seen it?
* what did the last clean pass look like, after a bad pass replaced it?

This module keeps every pass as an immutable JSONL record, following the same
storage contract as :mod:`src.scorecard_verdict_history` and
:mod:`src.news_item_store`: one record per line, canonical key order, a stable
``record_id`` used to skip duplicates, an exclusive ``flock`` around the append,
``fsync`` before the lock is released, and a bounded tail read. Only the pass
summary is stored, never the per-order findings - those stay in the JSON report
of the newest pass, and a history of findings would grow without bound.

Nothing here removes a record: pruning is :mod:`src.jsonl_retention` via
``scripts/prune_jsonl_stores.py``, which treats this file as the ``fill`` store.

Readers fail closed like the rest of the repository: a missing, unreadable,
empty or malformed file yields an empty history rather than raising, so a caller
must treat "no evidence" as "unknown", never as "everything matched".
"""

from __future__ import annotations

import fcntl
import json
import math
import os
from collections.abc import Iterable, Iterator, Mapping
from datetime import UTC, datetime
from typing import Any

from .fill_reconciliation_report import (
    STATUS_MATCHED,
    STATUS_NOT_CHECKABLE,
    STATUS_PARTIAL,
    STATUS_UNMATCHED,
)

FILL_HISTORY_SCHEMA_VERSION = 1

HISTORY_PATH_ENV = "TRADING_FILL_RECONCILIATION_HISTORY_FILE"
DEFAULT_FILL_HISTORY_FILE = "results/fill_reconciliation/pass_history.jsonl"

# Values that switch the history off deliberately, e.g. for a throwaway run.
DISABLED_VALUES = frozenset({"", "off", "none", "false", "no", "disabled"})

# The reconciliation timer runs hourly and the bot reconciles at every start, so
# a few thousand records are several months of passes. The streak helpers stop at
# the first pass that does not match what they count, so the window only has to
# cover a mismatch an operator has not fixed yet.
DEFAULT_READ_LIMIT = 1000
DEFAULT_DEDUPE_WINDOW = 512

_TAIL_CHUNK_BYTES = 65536

# Second bound on a tail read: even with a generous line limit, a reader must
# never scan an unbounded amount of disk. One megabyte covers thousands of pass
# records, far past any streak an operator would leave unaddressed.
_MAX_TAIL_BYTES = 1_048_576

# The record identity is the pass timestamp: one reconciliation pass per second
# is the natural key, so a re-run of the same pass is not stored twice.
RECORD_ID_PREFIX = "pass:"


def _iso_utc(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_pass_timestamp(value: Any) -> datetime | None:
    """Parse a history timestamp, or ``None`` when it is unusable.

    Accepts both the ISO text used in a stored record and the ``datetime`` a
    fresh :class:`~src.fill_reconciliation_report.ReconciliationReport` carries,
    so the caller never has to convert before appending.
    """
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str) and value.strip():
        try:
            moment = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def resolve_fill_history_path(
    environ: Mapping[str, str] | None = None,
    *,
    default: str = DEFAULT_FILL_HISTORY_FILE,
) -> str:
    """Resolve the history path from the environment.

    An explicit disabled value returns ``""``, which every helper treats as
    "history off": the caller keeps working exactly as it did before this module
    existed, and the retention policy skips the store for the same reason.
    """
    env = os.environ if environ is None else environ
    raw = env.get(HISTORY_PATH_ENV)
    if raw is None:
        return default
    if raw.strip().lower() in DISABLED_VALUES:
        return ""
    return raw.strip()


def _field(report: Any, key: str) -> Any:
    """Read one pass field from a report object or its dict form."""
    if isinstance(report, Mapping):
        return report.get(key)
    return getattr(report, key, None)


def _int_or(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _float_or(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return default if math.isnan(number) else number


def _count(counts: Mapping[str, Any], key: str) -> int:
    return _int_or(counts.get(key), 0)


def _record_identity(record: Mapping[str, Any]) -> str:
    stamp = str(record.get("timestamp_utc") or "").strip()
    if not stamp:
        return ""
    return f"{RECORD_ID_PREFIX}{stamp}"


def to_pass_record(report: Any) -> dict[str, Any] | None:
    """Normalise one reconciliation pass into an immutable history record.

    A pass without a usable timestamp is rejected (``None``): an unattributable
    pass would make the history untrustworthy, and every question the history
    answers is a question about *when*.
    """
    stamp = parse_pass_timestamp(_field(report, "checked_at"))
    if stamp is None:
        return None
    counts = _field(report, "counts")
    counts = counts if isinstance(counts, Mapping) else {}
    quantity_mismatch = _int_or(_field(report, "quantity_mismatch"))
    fee_mismatch = _int_or(_field(report, "fee_mismatch"))
    record: dict[str, Any] = {
        "schema_version": FILL_HISTORY_SCHEMA_VERSION,
        "timestamp_utc": _iso_utc(stamp),
        "record_id": _record_identity({"timestamp_utc": _iso_utc(stamp)}),
        "complete": bool(_field(report, "complete")),
        "reason": str(_field(report, "reason") or "").strip(),
        "lookback_days": _int_or(_field(report, "lookback_days")),
        "journal_rows": _int_or(_field(report, "journal_rows")),
        "orders": _int_or(_field(report, "orders")),
        "matched": _count(counts, STATUS_MATCHED),
        "partial_fills": _count(counts, STATUS_PARTIAL),
        "unmatched": _count(counts, STATUS_UNMATCHED),
        "not_checkable": _count(counts, STATUS_NOT_CHECKABLE),
        # An unmatched order is counted in ``quantity_mismatch`` as well as in
        # ``counts``, exactly as in the marker, so the two mismatch counters
        # together already cover every bad order - adding ``unmatched`` again
        # would report one order twice. The per-order detail stays in the JSON
        # report of the newest pass.
        "quantity_mismatch": quantity_mismatch,
        "fee_mismatch": fee_mismatch,
        "mismatches": quantity_mismatch + fee_mismatch,
        "exchange_calls": _int_or(_field(report, "exchange_calls")),
        "exchange_errors": _int_or(_field(report, "exchange_errors")),
        "journal_quantity_base": round(_float_or(_field(report, "journal_quantity_base")), 8),
        "exchange_quantity_base": round(_float_or(_field(report, "exchange_quantity_base")), 8),
        "journal_fee_base": round(_float_or(_field(report, "journal_fee_base")), 8),
        "exchange_fee_base": round(_float_or(_field(report, "exchange_fee_base")), 8),
    }
    return record


def _iter_tail_lines(path: str, limit: int) -> list[bytes]:
    """Read at most ``limit`` trailing lines without loading the whole file."""
    if limit <= 0:
        return []
    try:
        with open(path, "rb") as raw:
            raw.seek(0, os.SEEK_END)
            position = raw.tell()
            if position == 0:
                return []
            collected: list[bytes] = []
            partial = b""
            scanned = 0
            while position > 0 and len(collected) < limit and scanned < _MAX_TAIL_BYTES:
                step = min(_TAIL_CHUNK_BYTES, position)
                position -= step
                raw.seek(position)
                block = raw.read(step) + partial
                scanned += step
                parts = block.split(b"\n")
                partial = parts[0]
                collected[0:0] = [part for part in parts[1:] if part.strip()]
            if position == 0 and partial:
                collected.insert(0, partial)
            return collected[-limit:]
    except OSError:
        return []


def _iter_records(lines: Iterable[bytes | str]) -> Iterator[dict[str, Any]]:
    for line in lines:
        if isinstance(line, bytes):
            line = line.decode("utf-8", errors="replace")
        if not line or not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("record_id"):
            yield record


def _ensure_trailing_newline(path: str) -> bool:
    """Repair a torn final line before appending. Returns True when repaired."""
    try:
        with open(path, "rb") as raw:
            raw.seek(0, os.SEEK_END)
            if raw.tell() == 0:
                return False
            raw.seek(-1, os.SEEK_END)
            if raw.read(1) == b"\n":
                return False
    except OSError:
        return False
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("\n")
    return True


def append_pass_record(
    path: str,
    report: Any,
    *,
    dedupe_window: int = DEFAULT_DEDUPE_WINDOW,
) -> str:
    """Append one pass record. Returns ``appended``, ``duplicate`` or ``invalid``.

    Never rewrites existing lines and never raises for an I/O problem - a
    reconciliation run must not fail because its history could not be written,
    and the pass marker stays the authoritative summary either way.
    """
    record = to_pass_record(report)
    if record is None:
        return "invalid"
    if not path:
        return "disabled"
    try:
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        with open(path, "a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                _ensure_trailing_newline(path)
                known = {
                    str(existing.get("record_id"))
                    for existing in _iter_records(_iter_tail_lines(path, dedupe_window))
                }
                record_id = str(record["record_id"])
                if record_id in known:
                    return "duplicate"
                handle.write(json.dumps(record, sort_keys=True, ensure_ascii=True))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        return "error"
    return "appended"


def append_pass_from_env(
    report: Any,
    *,
    environ: Mapping[str, str] | None = None,
    dedupe_window: int = DEFAULT_DEDUPE_WINDOW,
) -> str:
    """Append one pass to the history path the environment configures.

    A single call for both writers - ``src.bot_runtime`` at bot startup and
    ``scripts/reconcile_fills.py`` for the timer - so neither has to know the
    path rule, and neither grows the reconciliation module, which is pinned at
    its size ceiling.
    """
    return append_pass_record(
        resolve_fill_history_path(environ), report, dedupe_window=dedupe_window
    )


def read_pass_history(
    path: str, *, limit: int = DEFAULT_READ_LIMIT
) -> list[dict[str, Any]]:
    """Return the most recent records, oldest first, skipping unreadable lines."""
    if not path or not os.path.exists(path):
        return []
    lines = _iter_tail_lines(path, limit if limit > 0 else DEFAULT_READ_LIMIT)
    return list(_iter_records(lines))


def latest_pass_record(path: str) -> dict[str, Any] | None:
    """The newest usable history record, or ``None``."""
    records = read_pass_history(path, limit=1)
    return records[-1] if records else None


def is_mismatch_record(record: Mapping[str, Any]) -> bool:
    """Whether one record is a *complete* pass that found something wrong.

    An incomplete pass is deliberately not a mismatch: it means the journal is
    unverified, which is a different failure mode with its own alert.
    """
    if not bool(record.get("complete")):
        return False
    return _int_or(record.get("mismatches")) > 0


def mismatch_streak_of(records: Iterable[Mapping[str, Any]]) -> int:
    """How many trailing records of ``records`` (oldest first) found a mismatch.

    Split out from :func:`mismatch_streak` so a reader that already has the
    records - the health exporter, a test - does not tail the file twice.
    """
    streak = 0
    for record in reversed(list(records)):
        if not is_mismatch_record(record):
            break
        streak += 1
    return streak


def mismatch_streak(path: str) -> int:
    """How many consecutive passes at the end of the history found a mismatch."""
    return mismatch_streak_of(read_pass_history(path))


def first_mismatch_of(records: Iterable[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """Oldest record of the newest mismatch streak - when it started."""
    streak = []
    for record in reversed(list(records)):
        if not is_mismatch_record(record):
            break
        streak.append(record)
    return streak[-1] if streak else None


def first_mismatch_record(path: str) -> Mapping[str, Any] | None:
    """Oldest record of the newest mismatch streak - when it started."""
    return first_mismatch_of(read_pass_history(path))


def read_mismatch_records(path: str, limit: int = 0) -> list[dict[str, Any]]:
    """Mismatch passes of the newest streak, newest first.

    ``limit`` caps the result; the streak itself is never cut short, because a
    truncated streak would answer "when did this appear" with the wrong date.
    """
    if limit < 0:
        return []
    found: list[dict[str, Any]] = []
    for record in reversed(read_pass_history(path)):
        if not is_mismatch_record(record):
            break
        found.append(record)
    if limit:
        return found[:limit]
    return found


def history_stats(path: str, now: datetime | None = None) -> dict[str, Any]:
    """Small summary for logging and monitoring of the history itself."""
    stats: dict[str, Any] = {
        "path": path,
        "enabled": bool(path),
        "exists": bool(path) and os.path.exists(path),
        "records": 0,
        "newest_timestamp_utc": None,
        "newest_complete": None,
        "newest_mismatches": None,
        "mismatch_streak": 0,
        "age_seconds": None,
    }
    if not stats["enabled"]:
        stats["reason"] = "disabled"
        return stats
    if not stats["exists"]:
        stats["reason"] = "missing"
        return stats
    records = read_pass_history(path)
    stats["records"] = len(records)
    if records:
        newest = records[-1]
        stats["newest_timestamp_utc"] = str(newest.get("timestamp_utc") or "") or None
        stats["newest_complete"] = bool(newest.get("complete"))
        stats["newest_mismatches"] = _int_or(newest.get("mismatches"))
        stats["mismatch_streak"] = mismatch_streak(path)
    stats["age_seconds"] = history_age_seconds(path, now)
    return stats


def history_age_seconds(path: str, now: datetime | None = None) -> float | None:
    """Seconds since the newest history record, or ``None`` when unusable."""
    newest = latest_pass_record(path)
    if newest is None:
        return None
    stamp = parse_pass_timestamp(newest.get("timestamp_utc"))
    if stamp is None:
        return None
    reference = now or datetime.now(UTC)
    return max(0.0, (reference - stamp).total_seconds())


__all__ = [
    "DEFAULT_DEDUPE_WINDOW",
    "DEFAULT_FILL_HISTORY_FILE",
    "DEFAULT_READ_LIMIT",
    "DISABLED_VALUES",
    "FILL_HISTORY_SCHEMA_VERSION",
    "HISTORY_PATH_ENV",
    "RECORD_ID_PREFIX",
    "append_pass_from_env",
    "append_pass_record",
    "first_mismatch_of",
    "first_mismatch_record",
    "history_age_seconds",
    "history_stats",
    "is_mismatch_record",
    "latest_pass_record",
    "mismatch_streak",
    "mismatch_streak_of",
    "parse_pass_timestamp",
    "read_mismatch_records",
    "read_pass_history",
    "resolve_fill_history_path",
    "to_pass_record",
]
