"""Configuration for the cluster-wide safety store (kill switch and risk state).

Audit point 4 keeps the kill switch and the risk-state file host-local on the
single-Pi profile, and audit point 6 says a local file lock alone does not
coordinate nodes: on the CM5 cluster more than one process may act for one
Kraken account, so a switch only one node can see is not a switch. The store is
therefore selected once, explicitly, at startup:

* shared safety disabled (the Pi and x86-64 default) - local files only, no
  PostgreSQL, no second node, nothing new required;
* shared safety enabled - PostgreSQL only, reusing the DSN and account scope of
  the existing cluster execution lease.

There is no automatic fallback in either direction. A configured-but-unreachable
shared store blocks new orders; it never silently becomes a local file, because
that would let one node trade on state the other nodes cannot see.

This module only resolves and validates that choice. It never opens a
connection and never imports a database driver, so importing it on a Pi is free.
"""
from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

#: Default marker the bot writes for the operational-health exporter.
DEFAULT_SHARED_SAFETY_HEALTH_FILE = "results/shared_safety/latest_status.env"
#: Default PostgreSQL schema holding the shared safety rows.
DEFAULT_SHARED_SAFETY_SCHEMA = "trading_safety"
#: Default maximum accepted age of the authoritative shared risk state.
DEFAULT_SHARED_SAFETY_MAX_AGE_SECONDS = 300
#: Default PostgreSQL connect timeout in seconds.
DEFAULT_SHARED_SAFETY_CONNECT_TIMEOUT_SECONDS = 5.0
#: Default retry limit of the compare-and-swap loop in the coordinator.
DEFAULT_SHARED_SAFETY_CAS_RETRIES = 3

#: Safety modes the shared store distinguishes, so a paper shadow process can
#: never read or write the live account's safety state by accident.
SAFETY_MODES: tuple[str, ...] = ("live", "paper", "simulation")

#: A schema name is interpolated into SQL, so it is restricted to a plain
#: lowercase identifier instead of being quoted and trusted.
_SCHEMA_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]{0,62}")

_TRUE_VALUES = frozenset({"1", "true", "yes", "y", "on"})


class SharedSafetyConfigError(ValueError):
    """The shared safety store is configured in a way that cannot be honoured."""


@dataclass(frozen=True)
class SharedSafetySettings:
    """Resolved, validated shared-safety configuration."""

    enabled: bool
    database_url: str
    account_id: str
    venue: str
    mode: str
    schema: str
    max_state_age_seconds: int
    connect_timeout_seconds: float
    cas_retries: int
    health_file: str
    risk_state_file: str
    kill_switch_file: str


def _source(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    """An explicit mapping wins; otherwise the real process environment."""
    return os.environ if environ is None else environ


def _raw(source: Mapping[str, str], name: str) -> str | None:
    value = source.get(name)
    if value is None:
        return None
    return value.strip().strip('"').strip("'")


def _parse_bool(source: Mapping[str, str], name: str, default: bool) -> bool:
    raw = _raw(source, name)
    if not raw:
        return default
    return raw.lower() in _TRUE_VALUES


def _parse_int(
    source: Mapping[str, str], name: str, default: int, *, minimum: int
) -> int:
    raw = _raw(source, name)
    if raw is None:
        value = default
    else:
        try:
            value = int(raw)
        except ValueError as exc:
            raise SharedSafetyConfigError(f"{name} must be an integer") from exc
    if value < minimum:
        raise SharedSafetyConfigError(f"{name} must be at least {minimum}")
    return value


def _parse_float(
    source: Mapping[str, str], name: str, default: float, *, minimum: float
) -> float:
    raw = _raw(source, name)
    if raw is None:
        value = default
    else:
        try:
            value = float(raw)
        except ValueError as exc:
            raise SharedSafetyConfigError(f"{name} must be a number") from exc
    if not math.isfinite(value) or value < minimum:
        raise SharedSafetyConfigError(
            f"{name} must be finite and at least {minimum}")
    return value


def _parse_text(source: Mapping[str, str], name: str, default: str) -> str:
    raw = _raw(source, name)
    return default if raw is None else raw


def _require_text(value: str, name: str) -> str:
    if not value.strip() or "\x00" in value or any(
        character.isspace() for character in value
    ):
        raise SharedSafetyConfigError(
            f"{name} is required when shared safety is enabled"
        )
    return value.strip()


def _resolve_mode(
    source: Mapping[str, str], config: Any, dry_run: bool | None
) -> str:
    """Map the process to one safety mode, with an explicit operator override."""
    override = _parse_text(source, "TRADING_CLUSTER_SHARED_SAFETY_MODE", "")
    if override:
        mode = override.strip().lower()
        if mode not in SAFETY_MODES:
            raise SharedSafetyConfigError(
                "TRADING_CLUSTER_SHARED_SAFETY_MODE must be one of "
                + ", ".join(SAFETY_MODES)
            )
        return mode
    is_dry_run = bool(getattr(config, "dry_run", True)) if dry_run is None else dry_run
    return "paper" if is_dry_run else "live"


def load_shared_safety_settings(
    config: Any,
    *,
    dry_run: bool | None = None,
    environ: Mapping[str, str] | None = None,
) -> SharedSafetySettings:
    """Resolve the shared-safety backend choice for ``config``, failing closed.

    Enabled shared safety requires the cluster execution lease, its database URL
    and a stable account id: the lease answers *which process may execute*, the
    safety store answers *is the shared state safe to execute against*, and a
    store without the same account scope would guard the wrong account.
    """
    source = _source(environ)
    settings = SharedSafetySettings(
        enabled=_parse_bool(
            source,
            "TRADING_CLUSTER_SHARED_SAFETY_ENABLED",
            bool(getattr(config, "cluster_shared_safety_enabled", False)),
        ),
        database_url="",
        account_id="",
        venue=str(getattr(config, "exchange_name", "kraken")).lower(),
        mode=_resolve_mode(source, config, dry_run),
        schema=_parse_text(
            source, "TRADING_CLUSTER_SHARED_SAFETY_SCHEMA",
            DEFAULT_SHARED_SAFETY_SCHEMA),
        max_state_age_seconds=_parse_int(
            source, "TRADING_CLUSTER_SHARED_SAFETY_MAX_AGE_SECONDS",
            DEFAULT_SHARED_SAFETY_MAX_AGE_SECONDS, minimum=1),
        connect_timeout_seconds=_parse_float(
            source, "TRADING_CLUSTER_SHARED_SAFETY_CONNECT_TIMEOUT_SECONDS",
            DEFAULT_SHARED_SAFETY_CONNECT_TIMEOUT_SECONDS, minimum=0.1),
        cas_retries=_parse_int(
            source, "TRADING_CLUSTER_SHARED_SAFETY_CAS_RETRIES",
            DEFAULT_SHARED_SAFETY_CAS_RETRIES, minimum=0),
        health_file=_parse_text(
            source, "TRADING_CLUSTER_SHARED_SAFETY_HEALTH_FILE",
            DEFAULT_SHARED_SAFETY_HEALTH_FILE),
        risk_state_file=str(
            getattr(config, "risk_state_file", ".trading_risk_state.json")),
        kill_switch_file=str(
            getattr(config, "kill_switch_file", ".trading_kill_switch")),
    )
    if not settings.enabled:
        return settings
    return _validate_shared(settings, config)


def _validate_shared(
    settings: SharedSafetySettings, config: Any
) -> SharedSafetySettings:
    """Reject a shared-safety configuration that cannot be honoured."""
    if not bool(getattr(config, "cluster_execution_lease_enabled", False)):
        raise SharedSafetyConfigError(
            "Shared safety requires the cluster execution lease "
            "(TRADING_CLUSTER_EXECUTION_LEASE_ENABLED)"
        )
    database_url = _require_text(
        str(getattr(config, "cluster_execution_lease_database_url", "")),
        "TRADING_CLUSTER_EXECUTION_LEASE_DATABASE_URL",
    )
    account_id = _require_text(
        str(getattr(config, "execution_account_id", "")),
        "TRADING_EXECUTION_ACCOUNT_ID",
    )
    if not _SCHEMA_IDENTIFIER.fullmatch(settings.schema):
        raise SharedSafetyConfigError(
            "TRADING_CLUSTER_SHARED_SAFETY_SCHEMA must be a plain lowercase "
            "identifier"
        )
    if not settings.health_file.strip():
        raise SharedSafetyConfigError(
            "TRADING_CLUSTER_SHARED_SAFETY_HEALTH_FILE must not be empty"
        )
    return replace(settings, database_url=database_url, account_id=account_id)
