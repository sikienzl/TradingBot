"""The shared-safety status marker the operational-health exporter reads.

Audit point 4 makes the shared risk state the thing that authorises an order, so
an operator has to be able to answer "does this node still see a usable shared
state?" without logging into the database. The bot therefore publishes the same
status it used for its last decision to a small ``KEY=value`` marker, and
``scripts/export_operational_health.py`` turns that marker into gauges.

The marker is monitoring only. A write failure never changes a trading decision -
the store itself is what blocks or permits an order - but it does make the
monitoring state stale, which is exactly what the age gauge and the alert rules
turn into a finding. A missing, unreadable or malformed marker is reported as
absent rather than guessed at, so a broken file can never look like a healthy
store.

The format is the same shell-readable convention as every other task marker
(:mod:`src.task_status`), so the same reader parses all of them.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from src.task_status import (
    marker_lines,
    read_task_status,
    write_marker_file,
)

if TYPE_CHECKING:  # pragma: no cover - typing only, keeps the layer edge lazy
    from src.shared_safety_store import SharedSafetyStatus

#: Marker layout version. A reader that does not know the version reports absent.
HEALTH_SCHEMA_VERSION = 1

#: Keys in the order they are written. Every value is an int except ``reason``.
MARKER_KEYS: tuple[str, ...] = (
    "schema_version",
    "enabled",
    "store_up",
    "status_present",
    "state_present",
    "state_fresh",
    "kill_switch_active",
    "pending_order",
    "checked_unixtime",
    "reason",
)

_MARKER_PREFIX = ".shared-safety-health-"


@dataclass(frozen=True)
class SharedSafetyHealth:
    """One published shared-safety status, as the exporter consumes it.

    ``checked_at`` is when the bot last asked the store, not when the marker was
    written: a process that stopped calling the store must age the marker out.
    """

    enabled: int
    store_up: int
    status_present: int
    state_present: int
    state_fresh: int
    kill_switch_active: int
    pending_order: int
    checked_at: datetime
    reason: str


def health_from_status(status: SharedSafetyStatus) -> SharedSafetyHealth:
    """Turn the coordinator's operational status into a publishable record.

    The mapping lives here so the marker schema and its only producer stay
    together: adding a gauge means adding a key to ``MARKER_KEYS`` and a line
    here, and the reader refuses a marker that lost either one.
    """
    return SharedSafetyHealth(
        enabled=int(status.enabled),
        store_up=int(status.store_up),
        status_present=int(status.status_present),
        state_present=int(status.state_present),
        state_fresh=int(status.state_fresh),
        kill_switch_active=int(status.kill_switch_active),
        pending_order=int(status.pending_order),
        checked_at=status.checked_at,
        reason=str(status.reason),
    )


def health_marker_lines(health: SharedSafetyHealth) -> list[str]:
    """Canonical marker lines for one status."""
    return marker_lines(
        HEALTH_SCHEMA_VERSION,
        MARKER_KEYS,
        {
            "enabled": int(health.enabled),
            "store_up": int(health.store_up),
            "status_present": int(health.status_present),
            "state_present": int(health.state_present),
            "state_fresh": int(health.state_fresh),
            "kill_switch_active": int(health.kill_switch_active),
            "pending_order": int(health.pending_order),
            "checked_unixtime": int(health.checked_at.timestamp()),
            "reason": _single_line(health.reason),
        },
    )


def write_health_marker(path: str, health: SharedSafetyHealth) -> bool:
    """Atomically publish one status. ``False`` means monitoring is stale."""
    if not path:
        return False
    return write_marker_file(
        path, "\n".join(health_marker_lines(health)), _MARKER_PREFIX)


def read_health_marker(path: str) -> SharedSafetyHealth | None:
    """Parse the marker, or ``None`` when it is missing or unusable.

    Every field is required: a marker that lost a value cannot be turned into a
    gauge without guessing, and a guessed ``state_fresh 1`` would silence an
    alert that exists for exactly this case.
    """
    values = read_task_status(Path(path)) if path else None
    if values is None:
        return None
    if values.get("schema_version", "").strip() != str(HEALTH_SCHEMA_VERSION):
        return None
    fields: dict[str, int] = {}
    for key in (
        "enabled",
        "store_up",
        "status_present",
        "state_present",
        "state_fresh",
        "kill_switch_active",
        "pending_order",
        "checked_unixtime",
    ):
        try:
            fields[key] = int(values.get(key, "").strip())
        except ValueError:
            return None
    checked_at = _parse_checked_at(fields["checked_unixtime"])
    if checked_at is None:
        return None
    return SharedSafetyHealth(
        enabled=fields["enabled"],
        store_up=fields["store_up"],
        status_present=fields["status_present"],
        state_present=fields["state_present"],
        state_fresh=fields["state_fresh"],
        kill_switch_active=fields["kill_switch_active"],
        pending_order=fields["pending_order"],
        checked_at=checked_at,
        reason=values.get("reason", ""),
    )


def health_age_seconds(
    health: SharedSafetyHealth, now: datetime | None = None
) -> float | None:
    """Seconds since the status was checked, ``None`` when unparseable."""
    checked = health.checked_at
    if checked.tzinfo is None:
        return None
    reference = now or datetime.now(UTC)
    return max(0.0, (reference - checked.astimezone(UTC)).total_seconds())


def _parse_checked_at(unixtime: int) -> datetime | None:
    if unixtime <= 0:
        return None
    try:
        return datetime.fromtimestamp(unixtime, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _single_line(value: str) -> str:
    """Keep the reason inside one ``KEY=value`` line."""
    return " ".join(str(value).split())
