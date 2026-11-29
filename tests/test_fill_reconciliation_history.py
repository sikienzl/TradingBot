"""Tests for the append-only fill reconciliation pass history.

``src.fill_reconciliation`` publishes one pass at a time, so this module is the
only place that can answer "when did this mismatch appear, and how many passes
in a row have seen it". The tests therefore concentrate on the properties the
alerts depend on:

* a pass is stored exactly once, with a stable identity
* a broken, empty or missing file answers "unknown", never "clean"
* the streak and the start of a streak are correct after pruning or interleaved
  incomplete passes
* nothing here ever raises for an I/O problem, because a reconciliation pass must
  not fail because its history could not be written
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from src.fill_reconciliation_history import (
    _MAX_TAIL_BYTES,
    DEFAULT_DEDUPE_WINDOW,
    DEFAULT_FILL_HISTORY_FILE,
    DEFAULT_READ_LIMIT,
    FILL_HISTORY_SCHEMA_VERSION,
    HISTORY_PATH_ENV,
    RECORD_ID_PREFIX,
    append_pass_from_env,
    append_pass_record,
    first_mismatch_of,
    first_mismatch_record,
    history_age_seconds,
    history_stats,
    is_mismatch_record,
    latest_pass_record,
    mismatch_streak,
    mismatch_streak_of,
    parse_pass_timestamp,
    read_mismatch_records,
    read_pass_history,
    resolve_fill_history_path,
    to_pass_record,
)
from src.fill_reconciliation_report import (
    STATUS_MATCHED,
    STATUS_NOT_CHECKABLE,
    STATUS_PARTIAL,
    STATUS_UNMATCHED,
    ReconciliationReport,
    report_to_dict,
)

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


def iso(seconds_from_now: int = 0) -> str:
    return (NOW + timedelta(seconds=seconds_from_now)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _report(
    *,
    checked_at: datetime = NOW,
    complete: bool = True,
    reason: str = "reconciled",
    matched: int = 4,
    partial: int = 0,
    unmatched: int = 0,
    not_checkable: int = 0,
    quantity_mismatch: int = 0,
    fee_mismatch: int = 0,
    journal_quantity_base: float = 1000.0,
    exchange_quantity_base: float = 1000.0,
    journal_fee_base: float = 2.0,
    exchange_fee_base: float = 2.0,
    exchange_errors: int = 0,
) -> ReconciliationReport:
    return ReconciliationReport(
        complete=complete,
        reason=reason,
        checked_at=checked_at,
        lookback_days=30,
        base_currency="EUR",
        journal_rows=matched + partial + unmatched + not_checkable,
        orders=matched + partial + unmatched + not_checkable,
        counts={
            STATUS_MATCHED: matched,
            STATUS_PARTIAL: partial,
            STATUS_UNMATCHED: unmatched,
            STATUS_NOT_CHECKABLE: not_checkable,
        },
        findings=[],
        quantity_mismatch=quantity_mismatch,
        fee_mismatch=fee_mismatch,
        exchange_calls=2,
        exchange_errors=exchange_errors,
        journal_quantity_base=journal_quantity_base,
        exchange_quantity_base=exchange_quantity_base,
        journal_fee_base=journal_fee_base,
        exchange_fee_base=exchange_fee_base,
    )


def _payload(**overrides: Any) -> dict[str, Any]:
    """A stored-shaped record, for the helpers that only read a mapping."""
    payload = {
        "schema_version": FILL_HISTORY_SCHEMA_VERSION,
        "timestamp_utc": iso(),
        "record_id": f"{RECORD_ID_PREFIX}{iso()}",
        "complete": True,
        "reason": "reconciled",
        "lookback_days": 30,
        "journal_rows": 4,
        "orders": 4,
        "matched": 4,
        "partial_fills": 0,
        "unmatched": 0,
        "not_checkable": 0,
        "quantity_mismatch": 0,
        "fee_mismatch": 0,
        "mismatches": 0,
        "exchange_calls": 2,
        "exchange_errors": 0,
        "journal_quantity_base": 1000.0,
        "exchange_quantity_base": 1000.0,
        "journal_fee_base": 2.0,
        "exchange_fee_base": 2.0,
    }
    payload.update(overrides)
    return payload


def append(
    path: Path,
    *,
    seconds_from_now: int = 0,
    complete: bool = True,
    quantity_mismatch: int = 0,
    fee_mismatch: int = 0,
) -> str:
    """Append one pass through the real writer and return the outcome."""
    report = _report(
        checked_at=NOW + timedelta(seconds=seconds_from_now),
        complete=complete,
        reason="reconciled" if complete else "journal unreadable",
        matched=4 - quantity_mismatch,
        quantity_mismatch=quantity_mismatch,
        fee_mismatch=fee_mismatch,
    )
    return append_pass_record(str(path), report)


# ---------------------------------------------------------------------------
# timestamp parsing
# ---------------------------------------------------------------------------


def test_parse_pass_timestamp_accepts_report_and_record_shapes() -> None:
    assert parse_pass_timestamp(NOW) == NOW
    naive = datetime(2026, 11, 25, 12, 0)
    assert parse_pass_timestamp(naive) == NOW
    assert parse_pass_timestamp(iso()) == NOW
    assert parse_pass_timestamp("2026-11-25T12:00:00+00:00") == NOW
    shifted = parse_pass_timestamp("2026-11-25T13:00:00+01:00")
    assert shifted is not None and shifted == NOW
    assert parse_pass_timestamp("yesterday") is None
    assert parse_pass_timestamp("") is None
    assert parse_pass_timestamp(None) is None
    assert parse_pass_timestamp(1764072000) is None


def test_parse_pass_timestamp_normalises_to_utc() -> None:
    moment = parse_pass_timestamp("2026-11-25T12:00:00+02:00")
    assert moment is not None
    assert moment.utcoffset() == timedelta(0)
    assert moment.strftime("%Y-%m-%dT%H:%M:%SZ") == "2026-11-25T10:00:00Z"


# ---------------------------------------------------------------------------
# record shape
# ---------------------------------------------------------------------------


def test_to_pass_record_summarises_a_report() -> None:
    record = to_pass_record(_report(matched=2, partial=1, unmatched=1, quantity_mismatch=1))
    assert record is not None
    assert record["schema_version"] == FILL_HISTORY_SCHEMA_VERSION
    assert record["timestamp_utc"] == "2026-11-25T12:00:00Z"
    assert record["record_id"] == "pass:2026-11-25T12:00:00Z"
    assert record["complete"] is True
    assert record["reason"] == "reconciled"
    assert record["lookback_days"] == 30
    assert record["journal_rows"] == 4
    assert record["orders"] == 4
    assert record["matched"] == 2
    assert record["partial_fills"] == 1
    assert record["unmatched"] == 1
    assert record["not_checkable"] == 0
    assert record["quantity_mismatch"] == 1
    assert record["fee_mismatch"] == 0
    assert record["mismatches"] == 1
    assert record["exchange_calls"] == 2
    assert record["exchange_errors"] == 0
    assert record["journal_quantity_base"] == 1000.0


def test_to_pass_record_accepts_the_json_report_shape() -> None:
    """The exporter and the CLI both see ``report_to_dict`` output."""
    report = _report(matched=3, partial=1, quantity_mismatch=1, fee_mismatch=1)
    from_report = to_pass_record(report)
    from_dict = to_pass_record(report_to_dict(report))
    assert from_report == from_dict
    assert from_dict is not None
    assert from_dict["mismatches"] == 2


def test_to_pass_record_never_stores_the_per_order_findings() -> None:
    record = to_pass_record(_report())
    assert record is not None
    assert "findings" not in record
    assert "base_currency" not in record
    assert set(record) <= {
        "schema_version",
        "timestamp_utc",
        "record_id",
        "complete",
        "reason",
        "lookback_days",
        "journal_rows",
        "orders",
        "matched",
        "partial_fills",
        "unmatched",
        "not_checkable",
        "quantity_mismatch",
        "fee_mismatch",
        "mismatches",
        "exchange_calls",
        "exchange_errors",
        "journal_quantity_base",
        "exchange_quantity_base",
        "journal_fee_base",
        "exchange_fee_base",
    }


def test_to_pass_record_rejects_a_pass_without_a_usable_timestamp() -> None:
    broken = _report()
    assert to_pass_record(replace_checked_at(broken, None)) is None
    assert to_pass_record({}) is None
    assert to_pass_record({"checked_at": "not-a-time"}) is None
    assert to_pass_record({"checked_at": ""}) is None


def replace_checked_at(report: ReconciliationReport, value: Any) -> Any:
    from dataclasses import replace

    return replace(report, checked_at=value)


def test_to_pass_record_tolerates_missing_and_broken_fields() -> None:
    record = to_pass_record(
        {
            "checked_at": "2026-11-25T12:00:00Z",
            "complete": "true",
            "counts": "not-a-mapping",
            "quantity_mismatch": "3",
            "fee_mismatch": None,
            "journal_quantity_base": float("nan"),
            "exchange_fee_base": "abc",
            "lookback_days": True,
        }
    )
    assert record is not None
    assert record["complete"] is True
    assert record["matched"] == 0
    assert record["quantity_mismatch"] == 3
    assert record["fee_mismatch"] == 0
    assert record["mismatches"] == 3
    assert record["journal_quantity_base"] == 0.0
    assert record["exchange_fee_base"] == 0.0
    assert record["lookback_days"] == 0


def test_to_pass_record_rounds_the_base_totals() -> None:
    record = to_pass_record(
        {
            "checked_at": "2026-11-25T12:00:00Z",
            "complete": True,
            "journal_quantity_base": 1 / 3,
            "exchange_quantity_base": 12345678.123456789,
        }
    )
    assert record is not None
    assert record["journal_quantity_base"] == 0.33333333
    assert record["exchange_quantity_base"] == 12345678.12345679


# ---------------------------------------------------------------------------
# append / dedupe / failure handling
# ---------------------------------------------------------------------------


def test_append_then_duplicate_is_skipped(tmp_path: Path) -> None:
    path = tmp_path / "history" / "pass_history.jsonl"
    assert append(path) == "appended"
    assert append(path) == "duplicate"
    assert append(path, seconds_from_now=3600) == "appended"
    records = read_pass_history(str(path))
    assert [record["timestamp_utc"] for record in records] == [
        "2026-11-25T12:00:00Z",
        "2026-11-25T13:00:00Z",
    ]
    assert path.parent.is_dir()


def test_append_writes_canonical_json_one_record_per_line(tmp_path: Path) -> None:
    path = tmp_path / "pass_history.jsonl"
    append(path)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert lines[0] == json.dumps(record, sort_keys=True, ensure_ascii=True)
    assert path.read_text(encoding="utf-8").endswith("\n")


def test_append_disabled_invalid_and_error_outcomes(tmp_path: Path) -> None:
    assert append_pass_record("", _report()) == "disabled"
    assert append_pass_record(str(tmp_path / "x.jsonl"), {"reason": "no stamp"}) == "invalid"
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    assert append_pass_record(str(blocked / "pass_history.jsonl"), _report()) == "error"


def test_append_repairs_a_torn_final_line(tmp_path: Path) -> None:
    path = tmp_path / "pass_history.jsonl"
    assert append(path) == "appended"
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"record_id": "pass:trunc')
    assert append(path, seconds_from_now=3600) == "appended"
    records = read_pass_history(str(path))
    assert len(records) == 2
    assert records[-1]["timestamp_utc"] == "2026-11-25T13:00:00Z"


def test_append_never_rewrites_existing_records(tmp_path: Path) -> None:
    path = tmp_path / "pass_history.jsonl"
    append(path)
    before = path.read_bytes()
    append(path, seconds_from_now=3600, quantity_mismatch=1)
    after = path.read_bytes()
    assert after.startswith(before)
    assert len(after) > len(before)


def test_append_dedupe_window_only_scans_a_bounded_tail(tmp_path: Path) -> None:
    """A re-run of an old pass is not detected once it left the window."""
    path = tmp_path / "pass_history.jsonl"
    assert append(path, seconds_from_now=0) == "appended"
    for index in range(1, 5):
        assert append(path, seconds_from_now=index * 3600) == "appended"
    assert append(path, seconds_from_now=0, ) == "duplicate"
    assert append_pass_record(
        str(path), _report(checked_at=NOW), dedupe_window=1
    ) == "appended"
    assert len(read_pass_history(str(path), limit=0 or DEFAULT_READ_LIMIT)) == 6


def test_append_is_serialised_under_an_exclusive_lock(tmp_path: Path) -> None:
    """Concurrent writers must not interleave half-written records.

    ``flock`` is per open file description, so two threads with their own
    handles really do contend - which is what the hourly timer and a bot
    startup can do on a Pi.
    """
    import fcntl
    import threading

    path = tmp_path / "pass_history.jsonl"
    assert append(path) == "appended"
    outcomes: list[str] = []

    def write(offset: int) -> None:
        outcomes.append(append(path, seconds_from_now=1000 + offset))

    threads = [threading.Thread(target=write, args=(offset,)) for offset in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert outcomes == ["appended"] * 6
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 7
    assert all(json.loads(line) for line in lines)
    assert len(read_pass_history(str(path))) == 7
    # The lock is released again, so the next writer is not blocked forever.
    with path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def test_append_from_env_uses_the_configured_path(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "runs" / "passes.jsonl"
    monkeypatch.setenv(HISTORY_PATH_ENV, str(target))
    assert append_pass_from_env(_report()) == "appended"
    assert append_pass_from_env(_report()) == "duplicate"
    assert len(read_pass_history(str(target))) == 1
    monkeypatch.setenv(HISTORY_PATH_ENV, "off")
    later = _report(checked_at=NOW + timedelta(seconds=3600))
    assert append_pass_from_env(later) == "disabled"
    assert not (tmp_path / "off").exists()


# ---------------------------------------------------------------------------
# reading
# ---------------------------------------------------------------------------


def test_read_pass_history_is_oldest_first_and_skips_junk(tmp_path: Path) -> None:
    path = tmp_path / "pass_history.jsonl"
    append(path, seconds_from_now=0)
    with path.open("a", encoding="utf-8") as handle:
        handle.write("not json at all\n\n")
        handle.write(json.dumps({"no_record_id": True}) + "\n")
    append(path, seconds_from_now=3600, quantity_mismatch=1)
    records = read_pass_history(str(path))
    assert [record["timestamp_utc"] for record in records] == [
        "2026-11-25T12:00:00Z",
        "2026-11-25T13:00:00Z",
    ]


def test_read_pass_history_fails_closed(tmp_path: Path) -> None:
    assert read_pass_history("") == []
    assert read_pass_history(str(tmp_path / "absent.jsonl")) == []
    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    assert read_pass_history(str(empty)) == []
    junk = tmp_path / "junk.jsonl"
    junk.write_text("garbage\nmore garbage\n", encoding="utf-8")
    assert read_pass_history(str(junk)) == []
    assert latest_pass_record(str(junk)) is None
    assert mismatch_streak(str(junk)) == 0


def test_read_pass_history_bounds_the_tail_window(tmp_path: Path) -> None:
    path = tmp_path / "pass_history.jsonl"
    pad = "x" * 2000
    for index in range(600):
        report = _report(
            checked_at=NOW + timedelta(seconds=index),
            reason=f"pass-{index}-{pad}",
        )
        assert append_pass_record(str(path), report, dedupe_window=1) == "appended"
    assert path.stat().st_size > _MAX_TAIL_BYTES
    records = read_pass_history(str(path), limit=DEFAULT_READ_LIMIT)
    assert 0 < len(records) < 600
    assert records[-1]["reason"].startswith("pass-599")
    limited = read_pass_history(str(path), limit=3)
    assert [record["reason"][:8] for record in limited] == [
        "pass-597",
        "pass-598",
        "pass-599",
    ]
    # A non-positive limit means "the default window", not "nothing".
    assert len(read_pass_history(str(path), limit=0)) == len(records)


def test_latest_pass_record_is_the_newest(tmp_path: Path) -> None:
    path = tmp_path / "pass_history.jsonl"
    assert latest_pass_record(str(path)) is None
    append(path, seconds_from_now=0)
    append(path, seconds_from_now=3600, quantity_mismatch=2)
    latest = latest_pass_record(str(path))
    assert latest is not None
    assert latest["timestamp_utc"] == "2026-11-25T13:00:00Z"
    assert latest["mismatches"] == 2


# ---------------------------------------------------------------------------
# mismatch streaks - the question the alerts ask
# ---------------------------------------------------------------------------


def test_is_mismatch_record_needs_a_complete_pass_with_a_mismatch() -> None:
    assert is_mismatch_record(_payload(quantity_mismatch=1, mismatches=1)) is True
    assert is_mismatch_record(_payload(fee_mismatch=1, mismatches=1)) is True
    assert is_mismatch_record(_payload()) is False
    assert is_mismatch_record(_payload(mismatches=0, quantity_mismatch=4)) is False
    assert is_mismatch_record(
        _payload(complete=False, mismatches=3, quantity_mismatch=3)
    ) is False
    assert is_mismatch_record(_payload(mismatches="not a number")) is False
    assert is_mismatch_record({}) is False


def test_mismatch_streak_counts_trailing_bad_passes(tmp_path: Path) -> None:
    path = tmp_path / "pass_history.jsonl"
    for index, bad in enumerate((False, True, True, False, True, True)):
        append(
            path,
            seconds_from_now=index * 3600,
            quantity_mismatch=1 if bad else 0,
        )
    assert mismatch_streak(str(path)) == 2
    assert mismatch_streak("") == 0


def test_incomplete_pass_breaks_a_mismatch_streak(tmp_path: Path) -> None:
    path = tmp_path / "pass_history.jsonl"
    append(path, seconds_from_now=0, quantity_mismatch=1)
    append(path, seconds_from_now=3600, complete=False)
    append(path, seconds_from_now=7200, quantity_mismatch=1)
    assert mismatch_streak(str(path)) == 1


def test_mismatch_streak_of_reuses_records_the_caller_already_has(tmp_path: Path) -> None:
    path = tmp_path / "pass_history.jsonl"
    for index in (0, 1, 2):
        append(path, seconds_from_now=index * 3600, quantity_mismatch=1)
    records = read_pass_history(str(path))
    assert mismatch_streak_of(records) == 3
    assert mismatch_streak_of([]) == 0
    assert mismatch_streak_of(iter(records)) == 3


def test_first_mismatch_dates_the_newest_streak(tmp_path: Path) -> None:
    path = tmp_path / "pass_history.jsonl"
    # clean, bad, bad, clean, bad, bad  -> the newest streak started at pass 4
    for index, bad in enumerate((False, True, True, False, True, True)):
        append(
            path,
            seconds_from_now=index * 3600,
            quantity_mismatch=1 if bad else 0,
        )
    first = first_mismatch_record(str(path))
    assert first is not None
    assert first["timestamp_utc"] == "2026-11-25T16:00:00Z"
    assert first_mismatch_record("") is None

    records = read_pass_history(str(path))
    assert first_mismatch_of(records) is not None
    assert first_mismatch_of(records[:1]) is None
    assert first_mismatch_of([]) is None


def test_read_mismatch_records_returns_the_streak_newest_first(tmp_path: Path) -> None:
    path = tmp_path / "pass_history.jsonl"
    for index, bad in enumerate((True, False, True, True)):
        append(
            path,
            seconds_from_now=index * 3600,
            quantity_mismatch=1 if bad else 0,
            fee_mismatch=1 if bad else 0,
        )
    found = read_mismatch_records(str(path))
    assert [record["timestamp_utc"] for record in found] == [
        "2026-11-25T15:00:00Z",
        "2026-11-25T14:00:00Z",
    ]
    assert [record["timestamp_utc"] for record in read_mismatch_records(str(path), limit=1)] == [
        "2026-11-25T15:00:00Z",
    ]
    assert read_mismatch_records(str(path), limit=-1) == []
    assert read_mismatch_records("") == []


def test_streak_survives_a_long_unaddressed_mismatch(tmp_path: Path) -> None:
    """A streak longer than the read window must still be counted correctly."""
    path = tmp_path / "pass_history.jsonl"
    append(path, seconds_from_now=0)
    for index in range(1, DEFAULT_READ_LIMIT + 5):
        append(path, seconds_from_now=index * 60, quantity_mismatch=1)
    assert mismatch_streak(str(path)) >= DEFAULT_READ_LIMIT
    first = first_mismatch_record(str(path))
    assert first is not None
    assert first["timestamp_utc"] != "2026-11-25T12:00:00Z"


# ---------------------------------------------------------------------------
# age and stats of the history itself
# ---------------------------------------------------------------------------


def test_history_age_seconds_measures_the_newest_pass(tmp_path: Path) -> None:
    path = tmp_path / "pass_history.jsonl"
    assert history_age_seconds(str(path), NOW) is None
    append(path, seconds_from_now=-7200)
    assert history_age_seconds(str(path), NOW) == 7200.0
    # A pass in the future must not produce a negative age.
    append(path, seconds_from_now=3600)
    assert history_age_seconds(str(path), NOW) == 0.0


def test_history_age_seconds_fails_closed_on_unusable_content(tmp_path: Path) -> None:
    path = tmp_path / "pass_history.jsonl"
    path.write_text(
        json.dumps({**_payload(), "timestamp_utc": "not-a-time"}) + "\n",
        encoding="utf-8",
    )
    assert history_age_seconds(str(path), NOW) is None


def test_history_stats_reports_disabled_missing_and_present(tmp_path: Path) -> None:
    disabled = history_stats("")
    assert disabled["enabled"] is False
    assert disabled["reason"] == "disabled"
    assert disabled["records"] == 0

    missing = history_stats(str(tmp_path / "absent.jsonl"))
    assert missing["enabled"] is True
    assert missing["exists"] is False
    assert missing["reason"] == "missing"
    assert missing["age_seconds"] is None

    path = tmp_path / "pass_history.jsonl"
    append(path, seconds_from_now=-7200)
    append(path, seconds_from_now=-3600, quantity_mismatch=1)
    append(path, seconds_from_now=0, quantity_mismatch=2, fee_mismatch=1)
    stats = history_stats(str(path), NOW)
    assert stats["exists"] is True
    assert stats["records"] == 3
    assert stats["newest_timestamp_utc"] == "2026-11-25T12:00:00Z"
    assert stats["newest_complete"] is True
    assert stats["newest_mismatches"] == 3
    assert stats["mismatch_streak"] == 2
    assert stats["age_seconds"] == 0.0


def test_history_stats_of_an_empty_file_reports_no_records(tmp_path: Path) -> None:
    path = tmp_path / "pass_history.jsonl"
    path.write_text("\n\n", encoding="utf-8")
    stats = history_stats(str(path), NOW)
    assert stats["exists"] is True
    assert stats["records"] == 0
    assert stats["newest_timestamp_utc"] is None
    assert stats["mismatch_streak"] == 0
    assert stats["age_seconds"] is None


# ---------------------------------------------------------------------------
# path resolution
# ---------------------------------------------------------------------------


def test_resolve_fill_history_path_defaults_and_disables(monkeypatch) -> None:
    monkeypatch.delenv(HISTORY_PATH_ENV, raising=False)
    assert resolve_fill_history_path() == DEFAULT_FILL_HISTORY_FILE
    assert resolve_fill_history_path(default="elsewhere.jsonl") == "elsewhere.jsonl"
    for token in ("", "off", "none", "false", "no", "disabled", " OFF "):
        monkeypatch.setenv(HISTORY_PATH_ENV, token)
        assert resolve_fill_history_path() == ""
    monkeypatch.setenv(HISTORY_PATH_ENV, "  run/passes.jsonl  ")
    assert resolve_fill_history_path() == "run/passes.jsonl"


def test_resolve_fill_history_path_reads_an_explicit_mapping() -> None:
    assert resolve_fill_history_path({}) == DEFAULT_FILL_HISTORY_FILE
    assert resolve_fill_history_path({HISTORY_PATH_ENV: "x.jsonl"}) == "x.jsonl"
    assert resolve_fill_history_path({HISTORY_PATH_ENV: "off"}) == ""


def test_history_path_environment_is_the_single_source(tmp_path: Path, monkeypatch) -> None:
    """The writer and the reader must agree on one path rule."""
    target = tmp_path / "pass_history.jsonl"
    monkeypatch.setenv(HISTORY_PATH_ENV, str(target))
    assert append_pass_from_env(_report()) == "appended"
    path = resolve_fill_history_path()
    assert path == os.environ[HISTORY_PATH_ENV]
    assert mismatch_streak(path) == 0
    assert history_stats(path)["records"] == 1


def test_module_constants_are_stable() -> None:
    assert FILL_HISTORY_SCHEMA_VERSION == 1
    assert HISTORY_PATH_ENV == "TRADING_FILL_RECONCILIATION_HISTORY_FILE"
    assert DEFAULT_FILL_HISTORY_FILE == "results/fill_reconciliation/pass_history.jsonl"
    assert RECORD_ID_PREFIX == "pass:"
    assert DEFAULT_DEDUPE_WINDOW == 512
    assert DEFAULT_READ_LIMIT == 1000
    assert DEFAULT_READ_LIMIT > DEFAULT_DEDUPE_WINDOW
