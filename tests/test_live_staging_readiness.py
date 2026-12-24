from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import src.live_staging_readiness as readiness
from src.risk_state import RiskState
from src.shared_safety_config import SharedSafetySettings
from src.shared_safety_store import (
    KillSwitchSnapshot,
    SafetyStateMissing,
    SafetyStoreSnapshot,
    SafetyStoreUnavailable,
)


def test_live_configuration_requires_live_mode_credentials_and_clear_kill_switch(monkeypatch, tmp_path):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("EXCHANGE_NAME", "kraken")
    monkeypatch.setenv("KRAKEN_API_KEY", "key")
    monkeypatch.setenv("KRAKEN_API_SECRET", "secret")
    monkeypatch.setenv("TRADING_KILL_SWITCH_FILE", str(tmp_path / "kill-switch"))
    monkeypatch.setenv("TRADING_FILL_RECONCILIATION_ENABLED", "true")
    monkeypatch.setenv("SIMULATE_DATA", "false")
    monkeypatch.setenv("TRADING_RISK_STATE_FILE", str(tmp_path / "missing-risk-state.json"))

    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )

    checks = {check.name: check for check in readiness.check_configuration()}

    assert checks["live_mode_enabled"].passed is True
    assert checks["simulation_data_disabled"].passed is True
    assert checks["risk_state_readable"].passed is True
    assert checks["kraken_exchange"].passed is True
    assert checks["kraken_credentials"].passed is True
    assert checks["kill_switch_clear"].passed is True
    assert checks["fill_reconciliation_enabled"].passed is True


def test_live_configuration_fails_closed_when_kill_switch_exists(monkeypatch, tmp_path):
    kill_switch = tmp_path / "kill-switch"
    kill_switch.write_text("STOP", encoding="utf-8")
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("TRADING_KILL_SWITCH_FILE", str(kill_switch))
    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )

    checks = {check.name: check for check in readiness.check_configuration()}
    assert checks["kill_switch_clear"].passed is False


def test_scorecard_check_is_fail_closed(monkeypatch):
    monkeypatch.setattr(
        readiness,
        "scorecard_gate_settings",
        lambda: SimpleNamespace(evaluate=lambda: SimpleNamespace(
            allowed=False,
            reason="no scorecard",
            age_seconds=None,
        )),
    )

    check = readiness.check_scorecard()
    assert check.passed is False
    assert check.detail == "no scorecard"


def test_reconciliation_rejects_mismatches(monkeypatch):
    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )
    monkeypatch.setattr(
        readiness,
        "reconcile_journal_fills",
        lambda *_args, **_kwargs: SimpleNamespace(
            complete=True,
            has_mismatches=True,
            reason="reconciled",
            orders=3,
        ),
    )

    check = readiness.check_reconciliation(object())
    assert check.passed is False


def test_exchange_balance_requires_configured_base_currency(monkeypatch):
    class Exchange:
        def load_markets(self):
            return {"BTC/EUR": {}}

        def fetch_balance(self):
            return {"BTC": {"free": 0.1, "total": 0.1}}

        def fetch_open_orders(self):
            return []

    monkeypatch.setenv("BASE_CURRENCY", "EUR")
    checks = {check.name: check for check in readiness.check_exchange(Exchange())}

    assert checks["exchange_balance"].passed is False
    assert "EUR" in checks["exchange_balance"].detail


def test_exchange_checks_do_not_print_secrets(monkeypatch):
    class Exchange:
        def load_markets(self):
            return {"BTC/EUR": {}}

        def fetch_balance(self):
            return {"EUR": {"free": 10.0}}

        def fetch_open_orders(self):
            return []

    checks = readiness.check_exchange(Exchange())
    text = " ".join(check.detail for check in checks)
    assert "secret" not in text.lower()
    assert "key" not in text.lower()


def test_live_configuration_rejects_simulated_market_data(monkeypatch, tmp_path):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("SIMULATE_DATA", "true")
    monkeypatch.setenv("TRADING_RISK_STATE_FILE", str(tmp_path / "missing-risk-state.json"))
    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )

    checks = {check.name: check for check in readiness.check_configuration()}
    assert checks["simulation_data_disabled"].passed is False


def test_live_configuration_rejects_unwritable_risk_state(monkeypatch, tmp_path):
    risk_state = tmp_path / "risk-state.json"
    risk_state.write_text('{}', encoding="utf-8")
    monkeypatch.setenv("TRADING_RISK_STATE_FILE", str(risk_state))
    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )
    monkeypatch.setattr(readiness.os, "access", lambda *_args: False)

    checks = {check.name: check for check in readiness.check_configuration()}
    assert checks["risk_state_writable"].passed is False


def test_live_configuration_rejects_unreadable_risk_state(monkeypatch, tmp_path):
    risk_state = tmp_path / "risk-state.json"
    risk_state.write_text("{invalid", encoding="utf-8")
    monkeypatch.setenv("TRADING_RISK_STATE_FILE", str(risk_state))
    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )

    checks = {check.name: check for check in readiness.check_configuration()}
    assert checks["risk_state_readable"].passed is False


def test_fresh_state_is_recognized(monkeypatch, tmp_path):
    state_file = tmp_path / "state.json"
    state_file.write_text('{"last_recorded_fill_id": "abc123"}', encoding="utf-8")

    monkeypatch.setenv("TRADING_RISK_STATE_FILE", str(state_file))
    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )

    checks = {check.name: check for check in readiness.check_configuration()}
    assert checks["risk_state_age"].passed is True


def test_stale_state_is_detected(monkeypatch, tmp_path):
    state_file = tmp_path / "state.json"
    # State file with an old timestamp
    state_file.write_text(
        '{"last_recorded_fill_id": "abc123", "last_update": "2020-01-01T00:00:00Z"}',
        encoding="utf-8",
    )

    monkeypatch.setenv("TRADING_RISK_STATE_FILE", str(state_file))
    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )

    checks = {check.name: check for check in readiness.check_configuration()}
    assert checks["risk_state_age"].passed is False
    assert checks["risk_state_age"].detail == "Risk state is stale"


def test_missing_state_file_is_detected(monkeypatch, tmp_path):
    state_file = tmp_path / "missing-state.json"

    monkeypatch.setenv("TRADING_RISK_STATE_FILE", str(state_file))
    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )

    checks = {check.name: check for check in readiness.check_configuration()}
    assert checks["risk_state_file_exists"].passed is False
    assert checks["risk_state_file_exists"].detail == "Risk state file is missing"


def test_recorder_marker_is_respected(monkeypatch, tmp_path):
    state_file = tmp_path / "state.json"
    state_file.write_text('{"last_recorded_fill_id": "abc123"}', encoding="utf-8")

    monkeypatch.setenv("TRADING_RISK_STATE_FILE", str(state_file))
    monkeypatch.setenv("RECORDING_ENABLED", "true")
    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )

    checks = {check.name: check for check in readiness.check_configuration()}
    assert checks["recorder_marker"].passed is True


def test_market_data_requires_configuration(monkeypatch):
    monkeypatch.delenv("TRADING_MARKET_DATA_DIR", raising=False)

    checks = {check.name: check for check in readiness.check_market_data()}

    assert checks["market_data_configured"].passed is False
    assert checks["market_data_fresh"].passed is False


def test_market_data_rejects_stale_files(monkeypatch, tmp_path):
    (tmp_path / "tickers.csv").write_text(
        "observed_at_utc,symbol\n2026-12-13T10:00:00+00:00,ADA/EUR\n",
        encoding="utf-8",
    )
    (tmp_path / "candles_1m.csv").write_text(
        "timestamp_utc,symbol\n2026-12-13T10:00:00+00:00,ADA/EUR\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TRADING_MARKET_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TRADING_MARKET_DATA_MAX_AGE_SECONDS", "900")

    checks = {check.name: check for check in readiness.check_market_data(
        datetime(2026, 12, 13, 11, 0, tzinfo=UTC)
    )}

    assert checks["market_data_configured"].passed is True
    assert checks["market_data_fresh"].passed is False


def test_market_data_accepts_fresh_files(monkeypatch, tmp_path):
    (tmp_path / "tickers.csv").write_text(
        "observed_at_utc,symbol\n2026-12-13T10:59:30+00:00,ADA/EUR\n",
        encoding="utf-8",
    )
    (tmp_path / "candles_1m.csv").write_text(
        "timestamp_utc,symbol\n2026-12-13T10:59:00+00:00,ADA/EUR\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TRADING_MARKET_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TRADING_MARKET_DATA_MAX_AGE_SECONDS", "900")

    checks = {check.name: check for check in readiness.check_market_data(
        datetime(2026, 12, 13, 11, 0, tzinfo=UTC)
    )}

    assert checks["market_data_configured"].passed is True
    assert checks["market_data_fresh"].passed is True


# ---------------------------------------------------------------------------
# Cluster shared safety store
# ---------------------------------------------------------------------------
def _shared_env(monkeypatch, tmp_path):
    """A valid shared-safety environment: lease plus account scope."""
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("EXCHANGE_NAME", "kraken")
    monkeypatch.setenv("TRADING_KILL_SWITCH_FILE", str(tmp_path / "kill-switch"))
    monkeypatch.setenv("TRADING_RISK_STATE_FILE", str(tmp_path / "risk-state.json"))
    monkeypatch.setenv("TRADING_CLUSTER_EXECUTION_LEASE_ENABLED", "true")
    monkeypatch.setenv(
        "TRADING_CLUSTER_EXECUTION_LEASE_DATABASE_URL",
        "postgresql://user@db.example:5432/trading",
    )
    monkeypatch.setenv("TRADING_EXECUTION_ACCOUNT_ID", "acct-1")
    monkeypatch.setenv("TRADING_CLUSTER_SHARED_SAFETY_ENABLED", "true")


class _CoordinatorStub:
    """A coordinator whose probes and state read are scripted per test."""

    def __init__(
        self,
        settings,
        *,
        reachable=(True, "shared store reachable"),
        schema=(True, "safety schema present"),
        snapshot=None,
        read_error=None,
        kill=None,
    ) -> None:
        self._settings = settings
        self._reachable = reachable
        self._schema = schema
        self._snapshot = snapshot
        self._read_error = read_error
        self._kill = kill

    @property
    def settings(self):
        return self._settings

    def store_reachable(self):
        return self._reachable

    def schema_ready(self):
        return self._schema

    def read_snapshot(self):
        if self._read_error is not None:
            raise self._read_error
        return self._snapshot

    def kill_switch_snapshot(self):
        if self._kill is not None:
            return self._kill
        return KillSwitchSnapshot(False, "", None, True)


def _settings(tmp_path, **overrides):
    values = {
        "enabled": True,
        "database_url": "postgresql://user@db.example:5432/trading",
        "account_id": "acct-1",
        "venue": "kraken",
        "mode": "live",
        "schema": "trading_safety",
        "max_state_age_seconds": 300,
        "connect_timeout_seconds": 5.0,
        "cas_retries": 3,
        "health_file": str(tmp_path / "shared_safety/latest_status.env"),
        "risk_state_file": str(tmp_path / "risk-state.json"),
        "kill_switch_file": str(tmp_path / "kill-switch"),
    }
    values.update(overrides)
    return SharedSafetySettings(**values)


def _snapshot(*, age_seconds=10.0, revision=4, unreadable=False, pending=None):
    updated = datetime.now(UTC) - timedelta(seconds=age_seconds)
    state = replace(
        RiskState(updated_utc=updated, restored=True, revision=revision),
        pending_client_order_id=pending,
    )
    return SafetyStoreSnapshot(
        state=state,
        revision=revision,
        updated_utc=updated,
        pending_client_order_id=pending,
        unreadable=unreadable,
    )


def _patch_shared(monkeypatch, coordinator):
    monkeypatch.setattr(
        readiness, "build_shared_safety_coordinator", lambda config: coordinator
    )


def test_shared_safety_disabled_adds_no_shared_checks(monkeypatch, tmp_path):
    monkeypatch.delenv("TRADING_CLUSTER_SHARED_SAFETY_ENABLED", raising=False)

    assert readiness.check_shared_safety() == []


def test_disabled_shared_safety_keeps_the_local_risk_checks(monkeypatch, tmp_path):
    monkeypatch.setenv("TRADING_RISK_STATE_FILE", str(tmp_path / "risk-state.json"))
    monkeypatch.delenv("TRADING_CLUSTER_SHARED_SAFETY_ENABLED", raising=False)
    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )

    checks = {check.name: check for check in readiness.check_configuration()}

    assert "risk_state_file_exists" in checks
    assert "risk_state_age" in checks
    assert "shared_safety_configured" not in checks


def test_shared_safety_clear_when_store_and_state_are_usable(monkeypatch, tmp_path):
    _shared_env(monkeypatch, tmp_path)
    _patch_shared(monkeypatch, _CoordinatorStub(_settings(tmp_path),
                                               snapshot=_snapshot()))

    checks = {check.name: check for check in readiness.check_shared_safety()}

    assert set(checks) == set(readiness._SHARED_SAFETY_CHECK_NAMES)
    assert all(check.passed for check in checks.values())
    assert "account=acct-1" in checks["shared_safety_configured"].detail


def test_shared_safety_replaces_the_local_risk_checks(monkeypatch, tmp_path):
    _shared_env(monkeypatch, tmp_path)
    _patch_shared(monkeypatch, _CoordinatorStub(_settings(tmp_path),
                                               snapshot=_snapshot()))
    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )

    checks = {check.name: check for check in readiness.check_configuration()}

    # The local snapshot is intentionally unused in shared mode, so a cluster
    # process is never failed over a file it deliberately does not maintain.
    assert "risk_state_file_exists" not in checks
    assert "risk_state_age" not in checks
    assert "shared_safety_configured" not in checks


def test_invalid_shared_safety_configuration_fails_every_shared_check(monkeypatch, tmp_path):
    monkeypatch.setenv("TRADING_CLUSTER_SHARED_SAFETY_ENABLED", "true")
    # The lease is the required companion of a shared store and is absent here.
    monkeypatch.delenv("TRADING_CLUSTER_EXECUTION_LEASE_ENABLED", raising=False)

    checks = {check.name: check for check in readiness.check_shared_safety()}

    assert set(checks) == set(readiness._SHARED_SAFETY_CHECK_NAMES)
    assert all(check.passed is False for check in checks.values())
    assert "lease" in checks["shared_safety_configured"].detail
    assert checks["shared_kill_switch_clear"].detail.startswith("not evaluated:")


def test_invalid_shared_configuration_hides_the_local_risk_checks(monkeypatch, tmp_path):
    monkeypatch.setenv("TRADING_CLUSTER_SHARED_SAFETY_ENABLED", "true")
    monkeypatch.delenv("TRADING_CLUSTER_EXECUTION_LEASE_ENABLED", raising=False)
    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )

    checks = {check.name: check for check in readiness.check_configuration()}

    # The operator asked for a shared store, so the local file is not the risk
    # state and must not be presented as one.
    assert "risk_state_readable" not in checks
    assert readiness.shared_safety_enabled() is True


def test_unreachable_shared_store_fails_readiness(monkeypatch, tmp_path):
    _shared_env(monkeypatch, tmp_path)
    _patch_shared(
        monkeypatch,
        _CoordinatorStub(
            _settings(tmp_path),
            reachable=(False, "connection refused"),
            schema=(False, "connection refused"),
            read_error=SafetyStoreUnavailable("connection refused"),
        ),
    )

    checks = {check.name: check for check in readiness.check_shared_safety()}

    assert checks["shared_safety_reachable"].passed is False
    assert checks["shared_safety_schema_ready"].passed is False
    assert checks["shared_safety_state_present"].passed is False
    assert checks["shared_safety_state_readable"].passed is False
    assert checks["shared_safety_state_fresh"].passed is False
    assert "connection refused" in checks["shared_safety_state_readable"].detail


def test_missing_safety_tables_are_reported(monkeypatch, tmp_path):
    _shared_env(monkeypatch, tmp_path)
    _patch_shared(
        monkeypatch,
        _CoordinatorStub(
            _settings(tmp_path),
            schema=(False, "missing table(s): safety_risk_v1"),
            snapshot=_snapshot(),
        ),
    )

    checks = {check.name: check for check in readiness.check_shared_safety()}

    assert checks["shared_safety_schema_ready"].passed is False
    assert "safety_risk_v1" in checks["shared_safety_schema_ready"].detail


def test_missing_shared_risk_row_is_a_finding(monkeypatch, tmp_path):
    _shared_env(monkeypatch, tmp_path)
    _patch_shared(
        monkeypatch,
        _CoordinatorStub(
            _settings(tmp_path),
            read_error=SafetyStateMissing(
                "Shared risk state row is missing; seed it with "
                "scripts/manage_shared_safety_store.py"
            ),
        ),
    )

    checks = {check.name: check for check in readiness.check_shared_safety()}

    assert checks["shared_safety_state_present"].passed is False
    assert "manage_shared_safety_store" in checks["shared_safety_state_present"].detail
    assert checks["shared_safety_pending_order_clear"].passed is False


def test_unreadable_shared_state_is_reported_as_unreadable(monkeypatch, tmp_path):
    _shared_env(monkeypatch, tmp_path)
    _patch_shared(monkeypatch, _CoordinatorStub(_settings(tmp_path),
                                               snapshot=_snapshot(unreadable=True)))

    checks = {check.name: check for check in readiness.check_shared_safety()}

    assert checks["shared_safety_state_present"].passed is False
    assert checks["shared_safety_state_readable"].passed is False
    assert checks["shared_safety_state_fresh"].passed is False


def test_stale_shared_state_fails_freshness(monkeypatch, tmp_path):
    _shared_env(monkeypatch, tmp_path)
    _patch_shared(monkeypatch, _CoordinatorStub(_settings(tmp_path),
                                               snapshot=_snapshot(age_seconds=900)))

    checks = {check.name: check for check in readiness.check_shared_safety()}

    assert checks["shared_safety_state_present"].passed is True
    assert checks["shared_safety_state_readable"].passed is True
    assert checks["shared_safety_state_fresh"].passed is False
    assert "900s old" in checks["shared_safety_state_fresh"].detail


def test_active_shared_kill_switch_blocks_readiness(monkeypatch, tmp_path):
    _shared_env(monkeypatch, tmp_path)
    _patch_shared(
        monkeypatch,
        _CoordinatorStub(
            _settings(tmp_path),
            snapshot=_snapshot(),
            kill=KillSwitchSnapshot(True, "operator halt", None, True),
        ),
    )

    checks = {check.name: check for check in readiness.check_shared_safety()}

    assert checks["shared_kill_switch_clear"].passed is False
    assert "operator halt" in checks["shared_kill_switch_clear"].detail


def test_unreadable_shared_kill_switch_blocks_readiness(monkeypatch, tmp_path):
    _shared_env(monkeypatch, tmp_path)
    _patch_shared(
        monkeypatch,
        _CoordinatorStub(
            _settings(tmp_path),
            snapshot=_snapshot(),
            kill=KillSwitchSnapshot(True, "kill switch state unknown: boom",
                                    None, False),
        ),
    )

    checks = {check.name: check for check in readiness.check_shared_safety()}

    assert checks["shared_kill_switch_clear"].passed is False
    assert "unknown" in checks["shared_kill_switch_clear"].detail


def test_unresolved_reservation_blocks_readiness(monkeypatch, tmp_path):
    _shared_env(monkeypatch, tmp_path)
    _patch_shared(monkeypatch, _CoordinatorStub(_settings(tmp_path),
                                               snapshot=_snapshot(pending="cid-9")))

    checks = {check.name: check for check in readiness.check_shared_safety()}

    assert checks["shared_safety_pending_order_clear"].passed is False
