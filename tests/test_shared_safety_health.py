"""Tests for the shared-safety health marker the exporter consumes.

The marker is the only way the operational-health exporter learns about the
shared store, so the contract that matters is a negative one: a missing,
truncated or malformed marker must be reported as absent, never repaired into a
healthy-looking status.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from src.shared_safety_health import (
    HEALTH_SCHEMA_VERSION,
    MARKER_KEYS,
    SharedSafetyHealth,
    health_age_seconds,
    health_marker_lines,
    read_health_marker,
    write_health_marker,
)

CHECKED = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)


def _health(**overrides) -> SharedSafetyHealth:
    values = {
        "enabled": 1,
        "store_up": 1,
        "status_present": 1,
        "state_present": 1,
        "state_fresh": 1,
        "kill_switch_active": 0,
        "pending_order": 0,
        "checked_at": CHECKED,
        "reason": "shared state is fresh",
    }
    values.update(overrides)
    return SharedSafetyHealth(**values)


def _marker(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Round trip
# ---------------------------------------------------------------------------
def test_marker_round_trips_every_field(tmp_path):
    marker = tmp_path / "results/shared_safety/latest_status.env"
    health = _health()

    assert write_health_marker(str(marker), health) is True

    assert read_health_marker(str(marker)) == health


def test_marker_lines_are_ordered_and_complete(tmp_path):
    lines = health_marker_lines(_health())

    keys = [line.split("=", 1)[0] for line in lines]
    assert keys == list(MARKER_KEYS)
    assert lines[0] == f"schema_version={HEALTH_SCHEMA_VERSION}"


def test_reason_is_collapsed_to_one_line(tmp_path):
    lines = health_marker_lines(_health(reason="store down\nsecond line"))

    reason = [line for line in lines if line.startswith("reason=")]
    assert reason == ["reason=store down second line"]


def test_write_creates_the_parent_directories(tmp_path):
    marker = tmp_path / "deep/nested/latest_status.env"

    assert write_health_marker(str(marker), _health()) is True
    assert marker.is_file()


def test_empty_path_is_a_failed_publish(tmp_path):
    assert write_health_marker("", _health()) is False


# ---------------------------------------------------------------------------
# Absent or malformed markers are never guessed at
# ---------------------------------------------------------------------------
def test_missing_marker_is_absent(tmp_path):
    assert read_health_marker(str(tmp_path / "nope.env")) is None


def test_empty_path_reads_as_absent():
    assert read_health_marker("") is None


def test_marker_without_a_version_is_absent(tmp_path):
    marker = _marker(tmp_path / "latest_status.env", "enabled=1\nstore_up=1\n")

    assert read_health_marker(str(marker)) is None


def test_marker_from_another_version_is_absent(tmp_path):
    marker = _marker(
        tmp_path / "latest_status.env",
        "\n".join(
            line.replace(f"schema_version={HEALTH_SCHEMA_VERSION}", "schema_version=99")
            for line in health_marker_lines(_health())
        ),
    )

    assert read_health_marker(str(marker)) is None


def test_marker_missing_a_value_is_absent(tmp_path):
    lines = [
        line
        for line in health_marker_lines(_health())
        if not line.startswith("state_fresh=")
    ]
    marker = _marker(tmp_path / "latest_status.env", "\n".join(lines))

    assert read_health_marker(str(marker)) is None


def test_non_numeric_gauge_is_absent(tmp_path):
    lines = [
        line.replace("state_fresh=1", "state_fresh=unknown")
        for line in health_marker_lines(_health())
    ]
    marker = _marker(tmp_path / "latest_status.env", "\n".join(lines))

    assert read_health_marker(str(marker)) is None


def test_unusable_checked_time_is_absent(tmp_path):
    for raw in ("0", "-5", "not-a-time"):
        lines = [
            line
            if not line.startswith("checked_unixtime=")
            else f"checked_unixtime={raw}"
            for line in health_marker_lines(_health())
        ]
        marker = _marker(tmp_path / "latest_status.env", "\n".join(lines))

        assert read_health_marker(str(marker)) is None


def test_binary_marker_is_absent(tmp_path):
    marker = tmp_path / "latest_status.env"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_bytes(b"\x00\x01\x02")

    assert read_health_marker(str(marker)) is None


# ---------------------------------------------------------------------------
# Age of the published status
# ---------------------------------------------------------------------------
def test_age_is_measured_from_the_check_not_the_write(tmp_path):
    health = _health()

    age = health_age_seconds(health, now=CHECKED + timedelta(seconds=45))

    assert age == 45.0


def test_age_never_goes_negative(tmp_path):
    health = _health()

    assert health_age_seconds(health, now=CHECKED - timedelta(seconds=10)) == 0.0


def test_a_status_without_a_timezone_has_no_age():
    naive = datetime(2026, 12, 24, 12, 0, 0)

    assert health_age_seconds(_health(checked_at=naive)) is None
