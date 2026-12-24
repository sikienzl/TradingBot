"""Tests for the shared-safety store configuration (audit point 4 and 6).

The configuration is the only place that decides between the host-local file
backend and the cluster PostgreSQL backend, so these tests pin the three
properties the release profiles depend on:

* the Pi/x86 default stays local, needs no database and imports no driver;
* enabling shared safety without a complete cluster configuration fails loudly
  instead of quietly trading on host-local state;
* there is no fallback in either direction.
"""
from __future__ import annotations

import dataclasses

import pytest

from src.shared_safety_config import (
    DEFAULT_SHARED_SAFETY_CONNECT_TIMEOUT_SECONDS,
    DEFAULT_SHARED_SAFETY_HEALTH_FILE,
    DEFAULT_SHARED_SAFETY_MAX_AGE_SECONDS,
    DEFAULT_SHARED_SAFETY_SCHEMA,
    SharedSafetyConfigError,
    SharedSafetySettings,
    load_shared_safety_settings,
)


class _Config:
    """Minimal stand-in for the attributes the resolver reads from BotConfig."""

    def __init__(self, **overrides) -> None:
        self.exchange_name = "kraken"
        self.dry_run = True
        self.risk_state_file = ".trading_risk_state.json"
        self.kill_switch_file = ".trading_kill_switch"
        self.cluster_execution_lease_enabled = False
        self.cluster_execution_lease_database_url = ""
        self.execution_account_id = ""
        self.cluster_shared_safety_enabled = False
        for key, value in overrides.items():
            setattr(self, key, value)


CLUSTER_ENV = {
    "TRADING_CLUSTER_SHARED_SAFETY_ENABLED": "true",
}


def _cluster_config(**overrides) -> _Config:
    values = {
        "cluster_execution_lease_enabled": True,
        "cluster_execution_lease_database_url": "postgresql://example/db",
        "execution_account_id": "account-1",
    }
    values.update(overrides)
    return _Config(**values)


def test_default_is_local_and_needs_no_database():
    settings = load_shared_safety_settings(_Config(), environ={})

    assert settings.enabled is False
    assert settings.database_url == ""
    assert settings.account_id == ""
    assert settings.risk_state_file == ".trading_risk_state.json"
    assert settings.kill_switch_file == ".trading_kill_switch"


def test_defaults_match_the_documented_values():
    settings = load_shared_safety_settings(_Config(), environ={})

    assert settings.schema == DEFAULT_SHARED_SAFETY_SCHEMA
    assert settings.health_file == DEFAULT_SHARED_SAFETY_HEALTH_FILE
    assert settings.max_state_age_seconds == DEFAULT_SHARED_SAFETY_MAX_AGE_SECONDS
    assert (
        settings.connect_timeout_seconds
        == DEFAULT_SHARED_SAFETY_CONNECT_TIMEOUT_SECONDS
    )


def test_disabled_shared_safety_ignores_a_configured_database():
    config = _cluster_config()
    settings = load_shared_safety_settings(
        config, environ={"TRADING_CLUSTER_SHARED_SAFETY_ENABLED": "false"})

    assert settings.enabled is False
    assert settings.database_url == ""


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", "yes", "on", "y"])
def test_enabled_accepts_the_repository_boolean_spellings(raw):
    settings = load_shared_safety_settings(_cluster_config(), environ={
        "TRADING_CLUSTER_SHARED_SAFETY_ENABLED": raw,
    })

    assert settings.enabled is True
    assert settings.database_url == "postgresql://example/db"
    assert settings.account_id == "account-1"


def test_enabled_reuses_the_execution_lease_scope():
    settings = load_shared_safety_settings(_cluster_config(), environ=CLUSTER_ENV)

    assert settings.database_url == "postgresql://example/db"
    assert settings.account_id == "account-1"
    assert settings.venue == "kraken"


def test_enabled_requires_the_execution_lease():
    with pytest.raises(SharedSafetyConfigError, match="execution lease"):
        load_shared_safety_settings(_Config(), environ=CLUSTER_ENV)


@pytest.mark.parametrize(
    "overrides, fragment",
    [
        ({"cluster_execution_lease_database_url": ""}, "DATABASE_URL"),
        ({"cluster_execution_lease_database_url": "   "}, "DATABASE_URL"),
        ({"execution_account_id": ""}, "TRADING_EXECUTION_ACCOUNT_ID"),
        ({"execution_account_id": "acct one"}, "TRADING_EXECUTION_ACCOUNT_ID"),
        ({"execution_account_id": "acct\x00one"}, "TRADING_EXECUTION_ACCOUNT_ID"),
    ],
)
def test_enabled_fails_closed_on_an_incomplete_cluster_scope(overrides, fragment):
    with pytest.raises(SharedSafetyConfigError) as caught:
        load_shared_safety_settings(_cluster_config(**overrides), environ=CLUSTER_ENV)

    assert fragment in str(caught.value)


@pytest.mark.parametrize("schema", ["Trading Safety", "trading;drop", "1schema",
                                    "trading safety", "", "trading_safety\x00"])
def test_schema_must_be_a_plain_lowercase_identifier(schema):
    with pytest.raises(SharedSafetyConfigError, match="SCHEMA"):
        load_shared_safety_settings(_cluster_config(), environ={
            "TRADING_CLUSTER_SHARED_SAFETY_ENABLED": "true",
            "TRADING_CLUSTER_SHARED_SAFETY_SCHEMA": schema,
        })


@pytest.mark.parametrize("schema", ["trading_safety", "safety_v2", "_safety"])
def test_accepted_schema_identifiers(schema):
    settings = load_shared_safety_settings(_cluster_config(), environ={
        "TRADING_CLUSTER_SHARED_SAFETY_ENABLED": "true",
        "TRADING_CLUSTER_SHARED_SAFETY_SCHEMA": schema,
    })

    assert settings.schema == schema


@pytest.mark.parametrize("raw", ["0", "-1", "abc", ""])
def test_max_age_must_be_a_positive_integer(raw):
    with pytest.raises(SharedSafetyConfigError, match="MAX_AGE_SECONDS"):
        load_shared_safety_settings(_cluster_config(), environ={
            "TRADING_CLUSTER_SHARED_SAFETY_ENABLED": "true",
            "TRADING_CLUSTER_SHARED_SAFETY_MAX_AGE_SECONDS": raw,
        })


@pytest.mark.parametrize("raw", ["0", "-1", "nan", "inf", "soon"])
def test_connect_timeout_must_be_a_positive_finite_number(raw):
    with pytest.raises(SharedSafetyConfigError, match="CONNECT_TIMEOUT_SECONDS"):
        load_shared_safety_settings(_cluster_config(), environ={
            "TRADING_CLUSTER_SHARED_SAFETY_ENABLED": "true",
            "TRADING_CLUSTER_SHARED_SAFETY_CONNECT_TIMEOUT_SECONDS": raw,
        })


@pytest.mark.parametrize("raw", ["-1", "two"])
def test_cas_retry_limit_must_not_be_negative(raw):
    with pytest.raises(SharedSafetyConfigError, match="CAS_RETRIES"):
        load_shared_safety_settings(_cluster_config(), environ={
            "TRADING_CLUSTER_SHARED_SAFETY_ENABLED": "true",
            "TRADING_CLUSTER_SHARED_SAFETY_CAS_RETRIES": raw,
        })


def test_empty_health_file_is_rejected_when_shared_safety_is_on():
    with pytest.raises(SharedSafetyConfigError, match="HEALTH_FILE"):
        load_shared_safety_settings(_cluster_config(), environ={
            "TRADING_CLUSTER_SHARED_SAFETY_ENABLED": "true",
            "TRADING_CLUSTER_SHARED_SAFETY_HEALTH_FILE": "  ",
        })


@pytest.mark.parametrize("dry_run, expected", [(False, "live"), (True, "paper")])
def test_mode_follows_the_runtime_mode(dry_run, expected):
    settings = load_shared_safety_settings(
        _Config(dry_run=dry_run), environ={}, dry_run=None)

    assert settings.mode == expected


def test_explicit_dry_run_argument_overrides_the_config_attribute():
    settings = load_shared_safety_settings(
        _Config(dry_run=False), environ={}, dry_run=True)

    assert settings.mode == "paper"


@pytest.mark.parametrize("mode", ["live", "paper", "simulation"])
def test_operator_override_selects_the_scope(mode):
    settings = load_shared_safety_settings(_Config(), environ={
        "TRADING_CLUSTER_SHARED_SAFETY_MODE": mode,
    })

    assert settings.mode == mode


def test_unknown_operator_override_fails_closed():
    with pytest.raises(SharedSafetyConfigError, match="SHARED_SAFETY_MODE"):
        load_shared_safety_settings(_Config(), environ={
            "TRADING_CLUSTER_SHARED_SAFETY_MODE": "shadow",
        })


def test_settings_are_immutable():
    settings = load_shared_safety_settings(_Config(), environ={})

    with pytest.raises(dataclasses.FrozenInstanceError):
        settings.enabled = True  # type: ignore[misc]

    assert isinstance(settings, SharedSafetySettings)


def test_resolver_needs_no_database_driver(monkeypatch):
    """A Pi has no psycopg installed; resolving the config must not require it."""
    import builtins

    real_import = builtins.__import__

    def _blocked_import(name, *args, **kwargs):
        if name.split(".")[0] == "psycopg":
            raise ImportError("psycopg is not installed on this profile")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _blocked_import)
    settings = load_shared_safety_settings(_cluster_config(), environ=CLUSTER_ENV)

    assert settings.enabled is True
