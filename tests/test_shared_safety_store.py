"""Tests for the profile-selected shared safety store and its coordinator.

The store is the last authorisation in front of an order, so the tests pin the
fail-closed contract: every unknown (missing, corrupt, stale, unreachable,
unresolved) blocks the order, a denial never reserves, and the backend is
selected once with no fallback in either direction.
"""
from __future__ import annotations

import ast
import builtins
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from src import shared_safety_store as safety
from src import trading_safety_store as store_module
from src.risk_state import (
    TIMESTAMP_FORMAT,
    RiskState,
    read_risk_state,
    risk_state_to_payload,
    write_risk_state,
)
from src.shared_safety_config import (
    SharedSafetyConfigError,
    SharedSafetySettings,
)
from src.shared_safety_store import (
    KillSwitchSnapshot,
    LocalFileSafetyBackend,
    RiskMirror,
    SafetyStateStale,
    SafetyStoreConflict,
    SafetyStoreError,
    SafetyStoreSnapshot,
    SafetyStoreUnavailable,
    SharedSafetyCoordinator,
    build_shared_safety_coordinator,
)

NOW = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)


@dataclass
class _Config:
    """The attributes the coordinator and the config loader read."""

    dry_run: bool = True
    exchange_name: str = "kraken"
    risk_state_file: str = ".trading_risk_state.json"
    kill_switch_file: str = ".trading_kill_switch"
    max_daily_loss_pct: float = 5.0
    max_buys_per_hour: int = 4
    cluster_execution_lease_enabled: bool = False
    cluster_execution_lease_database_url: str = ""
    execution_account_id: str = ""
    cluster_shared_safety_enabled: bool = False


def _settings(
    root: str,
    *,
    enabled: bool = True,
    max_age: int = 300,
    cas_retries: int = 3,
) -> SharedSafetySettings:
    return SharedSafetySettings(
        enabled=enabled,
        database_url="postgresql://user@db.example:5432/trading" if enabled else "",
        account_id="acct-1" if enabled else "",
        venue="kraken",
        mode="paper",
        schema="trading_safety" if enabled else "",
        max_state_age_seconds=max_age,
        connect_timeout_seconds=5.0,
        cas_retries=cas_retries,
        health_file="results/shared_safety/latest_status.env",
        risk_state_file=f"{root}/risk_state.json",
        kill_switch_file=f"{root}/kill_switch",
    )


_UNSET = object()


def _snapshot(
    state: RiskState | None = None,
    revision: int = 7,
    *,
    updated_utc: datetime | None | object = _UNSET,
    unreadable: bool = False,
) -> SafetyStoreSnapshot:
    stamp = NOW if updated_utc is _UNSET else updated_utc
    # A real backend - file or row - only reports a stamp when durable state
    # existed, and such a snapshot is always "restored" for the startup log.
    loaded = replace(RiskState() if state is None else state, restored=stamp is not None)
    return SafetyStoreSnapshot(
        state=loaded,
        revision=revision,
        updated_utc=stamp,
        pending_client_order_id=loaded.pending_client_order_id,
        unreadable=unreadable,
    )


class FakeBackend:
    """A correct in-memory store, with optional injected failures."""

    def __init__(
        self,
        snapshot: SafetyStoreSnapshot | None = None,
        *,
        kill: KillSwitchSnapshot | None = None,
        read_error: Exception | None = None,
        write_errors: list[Exception] | None = None,
        kill_error: Exception | None = None,
        activate_error: Exception | None = None,
    ) -> None:
        self.snapshot = _snapshot() if snapshot is None else snapshot
        self.kill = (
            KillSwitchSnapshot(False, "", NOW, True) if kill is None else kill
        )
        self._read_error = read_error
        self._write_errors = list(write_errors or [])
        self._kill_error = kill_error
        self._activate_error = activate_error
        self.writes: list[tuple[RiskState, int, str | None]] = []
        self.activations: list[str] = []
        self.reads = 0

    def read_risk(self) -> SafetyStoreSnapshot:
        self.reads += 1
        if self._read_error is not None:
            raise self._read_error
        return self.snapshot

    def write_risk(
        self,
        state: RiskState,
        expected_revision: int,
        *,
        pending_client_order_id: str | None,
        now_utc: datetime,
    ) -> SafetyStoreSnapshot:
        if expected_revision != self.snapshot.revision:
            raise SafetyStoreConflict("another writer changed the state")
        if self._write_errors:
            raise self._write_errors.pop(0)
        self.writes.append((state, expected_revision, pending_client_order_id))
        written = replace(
            state,
            pending_client_order_id=pending_client_order_id,
            updated_utc=now_utc,
            revision=self.snapshot.revision + 1,
        )
        self.snapshot = _snapshot(written, written.revision, updated_utc=now_utc)
        return self.snapshot

    def read_kill_switch(self) -> KillSwitchSnapshot:
        if self._kill_error is not None:
            raise self._kill_error
        return self.kill

    def activate_kill_switch(self, reason: str, *, now_utc: datetime) -> None:
        if self._activate_error is not None:
            raise self._activate_error
        self.activations.append(reason)
        self.kill = KillSwitchSnapshot(True, reason, now_utc, True)


def _coordinator(
    backend: FakeBackend,
    settings: SharedSafetySettings,
    *,
    dry_run: bool = False,
) -> SharedSafetyCoordinator:
    return SharedSafetyCoordinator(
        backend,
        settings,
        environ={"DRY_RUN": "true" if dry_run else "false"},
    )


class _FakeRiskStore:
    """Stand-in for ``TradingSafetyStore`` rows, without a connection."""

    def __init__(
        self,
        *,
        risk: store_module.RiskSnapshot | None = None,
        risk_error: Exception | None = None,
        save_error: Exception | None = None,
        kill: store_module.KillSwitchRecord | None = None,
        kill_error: Exception | None = None,
        activate_error: Exception | None = None,
        missing: list[str] | None = None,
        tables_error: Exception | None = None,
        clear_error: Exception | None = None,
        initialize_error: Exception | None = None,
    ) -> None:
        self.risk = risk
        self._risk_error = risk_error
        self._save_error = save_error
        self.kill = kill
        self._kill_error = kill_error
        self._activate_error = activate_error
        self._missing = missing
        self._tables_error = tables_error
        self._clear_error = clear_error
        self._initialize_error = initialize_error
        self.saved: list[tuple[dict, int]] = []
        self.initialized = 0

    def load_risk(self, scope: store_module.Scope) -> store_module.RiskSnapshot:
        if self._risk_error is not None:
            raise self._risk_error
        assert self.risk is not None
        return self.risk

    def save_risk(
        self,
        scope: store_module.Scope,
        payload: dict,
        expected_version: int,
    ) -> store_module.RiskSnapshot:
        if self._save_error is not None:
            raise self._save_error
        self.saved.append((payload, expected_version))
        return store_module.RiskSnapshot(expected_version + 1, payload)

    def load_kill_switch(
        self, scope: store_module.Scope
    ) -> store_module.KillSwitchRecord:
        if self._kill_error is not None:
            raise self._kill_error
        assert self.kill is not None
        return self.kill

    def activate_kill_switch(
        self, scope: store_module.Scope, reason: str, *, updated_utc: datetime
    ) -> store_module.KillSwitchRecord:
        if self._activate_error is not None:
            raise self._activate_error
        self.kill = store_module.KillSwitchRecord(True, reason, updated_utc)
        return self.kill

    def missing_tables(self) -> list[str]:
        if self._tables_error is not None:
            raise self._tables_error
        return list(self._missing or ())

    def initialize(self) -> None:
        if self._initialize_error is not None:
            raise self._initialize_error
        self.initialized += 1

    def clear_kill_switch(
        self, scope: store_module.Scope, reason: str, *, updated_utc: datetime
    ) -> store_module.KillSwitchRecord:
        if self._clear_error is not None:
            raise self._clear_error
        self.kill = store_module.KillSwitchRecord(False, reason, updated_utc)
        return self.kill


def _pg_backend(tmp_path, store: _FakeRiskStore) -> safety.PostgresSafetyBackend:
    """Real backend object with the store swapped: no connection is opened."""
    backend = safety.PostgresSafetyBackend(_settings(str(tmp_path)))
    backend._store = store
    return backend


# ---------------------------------------------------------------------------
# Profile selection: no fallback in either direction
# ---------------------------------------------------------------------------
def test_module_scope_never_imports_the_postgres_driver():
    """The Pi profile must be able to import this module without psycopg."""
    tree = ast.parse(Path("src/shared_safety_store.py").read_text(encoding="utf-8"))
    top_level: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            top_level.extend(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_level.append(node.module.split(".")[0])
    assert "psycopg" not in top_level


def test_local_profile_selects_the_file_backend(tmp_path):
    config = _Config(risk_state_file=f"{tmp_path}/risk.json")
    coordinator = build_shared_safety_coordinator(
        config, dry_run=True, environ={"DRY_RUN": "true"}
    )
    assert coordinator.enabled is False
    assert isinstance(coordinator._backend, LocalFileSafetyBackend)


def test_cluster_profile_selects_the_postgres_backend(tmp_path):
    config = _Config(
        cluster_execution_lease_enabled=True,
        cluster_execution_lease_database_url=(
            "postgresql://user@db.example:5432/trading"
        ),
        execution_account_id="acct-1",
        risk_state_file=f"{tmp_path}/risk.json",
    )
    coordinator = build_shared_safety_coordinator(
        config,
        dry_run=True,
        environ={
            "DRY_RUN": "true",
            "TRADING_CLUSTER_SHARED_SAFETY_ENABLED": "true",
        },
    )
    assert coordinator.enabled is True
    assert isinstance(coordinator._backend, safety.PostgresSafetyBackend)
    assert coordinator.settings.mode == "paper"


def test_shared_safety_requires_the_execution_lease(tmp_path):
    config = _Config(risk_state_file=f"{tmp_path}/risk.json")
    with pytest.raises(SharedSafetyConfigError):
        build_shared_safety_coordinator(
            config,
            dry_run=True,
            environ={"TRADING_CLUSTER_SHARED_SAFETY_ENABLED": "true"},
        )


def test_missing_driver_blocks_instead_of_falling_back(tmp_path, monkeypatch):
    real_import = builtins.__import__

    def blocked(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "src" and "trading_safety_store" in tuple(fromlist or ()):
            raise ImportError("psycopg is not installed")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", blocked)
    with pytest.raises(SafetyStoreUnavailable) as raised:
        safety.PostgresSafetyBackend(_settings(str(tmp_path)))
    assert "new orders stay blocked" in str(raised.value)


# ---------------------------------------------------------------------------
# Host-local backend
# ---------------------------------------------------------------------------
def test_missing_local_file_is_a_neutral_first_run(tmp_path):
    backend = LocalFileSafetyBackend(_settings(str(tmp_path)))

    snapshot = backend.read_risk()

    assert snapshot.unreadable is False
    assert snapshot.revision == 0
    assert snapshot.updated_utc is None


def test_local_round_trip_and_revision_swap(tmp_path):
    settings = _settings(str(tmp_path))
    backend = LocalFileSafetyBackend(settings)
    write_risk_state(RiskState(), settings.risk_state_file, now_utc=NOW)

    snapshot = backend.read_risk()
    assert snapshot.unreadable is False
    assert snapshot.updated_utc is not None

    updated = backend.write_risk(
        replace(RiskState(), buy_pause_until_utc=NOW + timedelta(hours=1)),
        snapshot.revision,
        pending_client_order_id="cid-1",
        now_utc=NOW + timedelta(seconds=30),
    )
    assert updated.revision > snapshot.revision
    assert updated.pending_client_order_id == "cid-1"

    with pytest.raises(SafetyStoreConflict):
        backend.write_risk(
            RiskState(consecutive_losses=9),
            snapshot.revision,
            pending_client_order_id=None,
            now_utc=NOW,
        )
    persisted = read_risk_state(settings.risk_state_file)
    assert persisted.buy_pause_until_utc == NOW + timedelta(hours=1)
    assert persisted.pending_client_order_id == "cid-1"
    assert persisted.consecutive_losses == 0


def test_local_kill_switch_marker_is_read_and_written(tmp_path):
    settings = _settings(str(tmp_path))
    backend = LocalFileSafetyBackend(settings)

    assert backend.read_kill_switch().active is False

    backend.activate_kill_switch("manual drill", now_utc=NOW)

    active = backend.read_kill_switch()
    assert active.active is True
    assert active.reason == "uncertain_order_outcome: manual drill"


def test_local_kill_switch_marker_without_readable_contents(tmp_path):
    settings = _settings(str(tmp_path))
    Path(settings.kill_switch_file).mkdir()

    snapshot = LocalFileSafetyBackend(settings).read_kill_switch()

    assert snapshot.active is True
    assert snapshot.reason == "kill switch marker present"


# ---------------------------------------------------------------------------
# PostgreSQL backend
# ---------------------------------------------------------------------------
def test_missing_shared_row_names_the_seeding_script(tmp_path):
    backend = _pg_backend(
        tmp_path,
        _FakeRiskStore(risk_error=store_module.NotFound("risk state not found")),
    )

    with pytest.raises(SafetyStoreError) as raised:
        backend.read_risk()

    assert "manage_shared_safety_store" in str(raised.value)


def test_shared_state_revision_is_the_row_version(tmp_path):
    payload = {
        "version": 1,
        "updated_utc": NOW.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
        "daily_anchor_value": 1000.0,
        "consecutive_losses": 2,
        "pending_client_order_id": "cid-5",
    }
    backend = _pg_backend(tmp_path, _FakeRiskStore(risk=store_module.RiskSnapshot(9, payload)))

    snapshot = backend.read_risk()

    assert snapshot.revision == 9
    assert snapshot.state.revision == 9
    assert snapshot.state.consecutive_losses == 2
    assert snapshot.pending_client_order_id == "cid-5"
    assert snapshot.updated_utc == NOW


def test_corrupt_shared_state_is_a_store_error(tmp_path):
    backend = _pg_backend(
        tmp_path, _FakeRiskStore(risk=store_module.RiskSnapshot(3, "{ not json"))
    )

    with pytest.raises(SafetyStoreError) as raised:
        backend.read_risk()

    assert "invalid" in str(raised.value)


def test_database_outage_is_an_outage_on_every_path(tmp_path):
    backend = _pg_backend(
        tmp_path,
        _FakeRiskStore(
            risk_error=store_module.DatabaseError("connection reset by peer"),
            save_error=store_module.DatabaseError("connection reset by peer"),
            kill_error=store_module.DatabaseError("connection reset by peer"),
            activate_error=store_module.DatabaseError("connection reset by peer"),
        ),
    )

    for call in (
        backend.read_risk,
        lambda: backend.write_risk(
            RiskState(), 0, pending_client_order_id=None, now_utc=NOW
        ),
        backend.read_kill_switch,
        lambda: backend.activate_kill_switch("latch", now_utc=NOW),
    ):
        with pytest.raises(SafetyStoreUnavailable):
            call()


def test_shared_write_uses_the_row_version_as_the_swap_token(tmp_path):
    payload = replace(RiskState(consecutive_losses=1), pending_client_order_id="cid-1")
    backend = _pg_backend(
        tmp_path,
        _FakeRiskStore(risk=store_module.RiskSnapshot(4, {}),
                       save_error=store_module.Conflict("risk state version conflict")),
    )

    with pytest.raises(SafetyStoreConflict):
        backend.write_risk(payload, 4, pending_client_order_id="cid-1", now_utc=NOW)


def test_shared_write_returns_the_stored_row(tmp_path):
    store = _FakeRiskStore(risk=store_module.RiskSnapshot(4, {}))
    backend = _pg_backend(tmp_path, store)

    snapshot = backend.write_risk(
        RiskState(consecutive_losses=1), 4,
        pending_client_order_id="cid-1", now_utc=NOW,
    )

    assert store.saved[0][1] == 4
    assert store.saved[0][0]["pending_client_order_id"] == "cid-1"
    assert snapshot.revision == 5
    assert snapshot.pending_client_order_id == "cid-1"
    assert snapshot.state.consecutive_losses == 1


def test_kill_switch_row_that_was_never_written_is_clear(tmp_path):
    backend = _pg_backend(
        tmp_path,
        _FakeRiskStore(kill_error=store_module.NotFound("kill switch state not found")),
    )

    snapshot = backend.read_kill_switch()

    assert snapshot.active is False
    assert snapshot.readable is True


def test_shared_kill_switch_record_is_passed_through(tmp_path):
    backend = _pg_backend(
        tmp_path,
        _FakeRiskStore(kill=store_module.KillSwitchRecord(True, "operator latch", NOW)),
    )

    snapshot = backend.read_kill_switch()

    assert (snapshot.active, snapshot.reason, snapshot.updated_utc) == (
        True, "operator latch", NOW)

    backend.activate_kill_switch("second latch", now_utc=NOW + timedelta(minutes=1))
    assert backend.read_kill_switch().reason == "second latch"


# ---------------------------------------------------------------------------
# Coordinator: startup and staleness
# ---------------------------------------------------------------------------
def test_restore_refuses_unreadable_state(tmp_path):
    coordinator = _coordinator(
        FakeBackend(snapshot=_snapshot(unreadable=True)), _settings(str(tmp_path))
    )

    with pytest.raises(SafetyStoreError):
        coordinator.restore()


def test_live_refuses_a_stale_snapshot_and_dry_run_continues(tmp_path):
    old = _snapshot(updated_utc=NOW - timedelta(hours=2))

    live = _coordinator(FakeBackend(snapshot=old), _settings(str(tmp_path)))
    with pytest.raises(SafetyStateStale):
        live.restore(now_utc=NOW)

    paper = _coordinator(
        FakeBackend(snapshot=old), _settings(str(tmp_path)), dry_run=True
    )
    assert paper.restore(now_utc=NOW).stale is True


def test_local_profile_does_not_invent_a_freshness_rule(tmp_path):
    old = _snapshot(updated_utc=NOW - timedelta(hours=2))
    coordinator = _coordinator(
        FakeBackend(snapshot=old), _settings(str(tmp_path), enabled=False)
    )

    snapshot = coordinator.refresh(require_fresh=True, now_utc=NOW)

    assert snapshot.stale is False


def test_update_retries_then_blocks_new_orders(tmp_path):
    backend = FakeBackend(
        write_errors=[SafetyStoreConflict("1"), SafetyStoreConflict("2")]
    )
    coordinator = _coordinator(
        backend, _settings(str(tmp_path), cas_retries=2)
    )

    snapshot = coordinator.update(
        lambda state: RiskState(consecutive_losses=1), now_utc=NOW
    )
    assert snapshot.state.consecutive_losses == 1
    assert backend.reads == 3

    backend = FakeBackend(
        write_errors=[SafetyStoreConflict("1"), SafetyStoreConflict("2"),
                      SafetyStoreConflict("3")]
    )
    coordinator = _coordinator(backend, _settings(str(tmp_path), cas_retries=2))
    with pytest.raises(SafetyStoreConflict) as raised:
        coordinator.update(lambda state: RiskState(consecutive_losses=1), now_utc=NOW)
    assert "new orders stay blocked" in str(raised.value)
    assert backend.writes == []


def test_update_writes_the_reservation_in_the_same_swap(tmp_path):
    backend = FakeBackend()
    coordinator = _coordinator(backend, _settings(str(tmp_path)))

    snapshot = coordinator.update(
        lambda state: RiskState(consecutive_losses=2),
        pending_client_order_id="cid-9",
        now_utc=NOW,
    )

    assert backend.writes[0][2] == "cid-9"
    assert snapshot.pending_client_order_id == "cid-9"
    assert snapshot.state.consecutive_losses == 2


# ---------------------------------------------------------------------------
# Coordinator: pre-authorisation of one order
# ---------------------------------------------------------------------------
def blocked_backend(label: str) -> FakeBackend:
    if label == "kill switch active":
        return FakeBackend(kill=KillSwitchSnapshot(True, "latched", NOW, True))
    if label == "kill switch unknown":
        return FakeBackend(kill_error=SafetyStoreError("store down"))
    if label == "state unreadable":
        return FakeBackend(snapshot=_snapshot(unreadable=True))
    if label == "state stale":
        return FakeBackend(snapshot=_snapshot(updated_utc=NOW - timedelta(hours=2)))
    if label == "state timestamp unknown":
        return FakeBackend(snapshot=_snapshot(updated_utc=None))
    return FakeBackend(
        snapshot=_snapshot(RiskState(pending_client_order_id="cid-1"))
    )


@pytest.mark.parametrize(
    "label",
    [
        "kill switch active",
        "kill switch unknown",
        "state unreadable",
        "state stale",
        "state timestamp unknown",
        "pending reservation",
    ],
)
def test_every_unknown_state_denies_without_reserving(tmp_path, label):
    backend = blocked_backend(label)
    coordinator = _coordinator(backend, _settings(str(tmp_path)))

    result = coordinator.preflight_order(
        config=_Config(),
        action="buy",
        coin="BTC/USD",
        client_order_id="cid-2",
        portfolio_value=1000.0,
        now_utc=NOW,
    )

    assert result.allowed is False
    assert result.reservation_id is None
    assert backend.writes == []


def test_unknown_action_is_denied(tmp_path):
    coordinator = _coordinator(FakeBackend(), _settings(str(tmp_path)))

    result = coordinator.preflight_order(
        config=_Config(),
        action="short",
        coin="BTC/USD",
        client_order_id="cid-1",
        portfolio_value=1000.0,
        now_utc=NOW,
    )

    assert result.allowed is False
    assert "Unknown order action" in result.reason


def test_missing_client_order_id_is_denied(tmp_path):
    coordinator = _coordinator(FakeBackend(), _settings(str(tmp_path)))

    result = coordinator.preflight_order(
        config=_Config(),
        action="buy",
        coin="BTC/USD",
        client_order_id="  ",
        portfolio_value=1000.0,
        now_utc=NOW,
    )

    assert result.allowed is False
    assert "client order id" in result.reason


def test_unknown_portfolio_value_blocks_a_buy(tmp_path):
    coordinator = _coordinator(FakeBackend(), _settings(str(tmp_path)))

    result = coordinator.preflight_order(
        config=_Config(),
        action="buy",
        coin="BTC/USD",
        client_order_id="cid-1",
        portfolio_value=None,
        now_utc=NOW,
    )

    assert result.allowed is False
    assert "unknown" in result.reason


def test_hourly_buy_budget_is_enforced_before_reserving(tmp_path):
    state = RiskState(buy_timestamps_utc=[NOW - timedelta(minutes=1)] * 3)
    backend = FakeBackend(snapshot=_snapshot(state))
    coordinator = _coordinator(backend, _settings(str(tmp_path)))

    result = coordinator.preflight_order(
        config=_Config(max_buys_per_hour=3),
        action="buy",
        coin="BTC/USD",
        client_order_id="cid-1",
        portfolio_value=1000.0,
        now_utc=NOW,
    )

    assert result.allowed is False
    assert "BUY-Limit" in result.reason
    assert backend.writes == []


def test_daily_loss_limit_is_enforced_before_reserving(tmp_path):
    state = RiskState(anchor_value=1000.0)
    backend = FakeBackend(snapshot=_snapshot(state))
    coordinator = _coordinator(backend, _settings(str(tmp_path)))

    result = coordinator.preflight_order(
        config=_Config(max_daily_loss_pct=5.0),
        action="buy",
        coin="BTC/USD",
        client_order_id="cid-1",
        portfolio_value=900.0,
        now_utc=NOW,
    )

    assert result.allowed is False
    assert "Daily-Loss-Limit" in result.reason
    assert backend.writes == []


def test_sell_skips_the_buy_budget_and_still_reserves(tmp_path):
    state = RiskState(buy_timestamps_utc=[NOW - timedelta(minutes=1)] * 5)
    backend = FakeBackend(snapshot=_snapshot(state))
    coordinator = _coordinator(backend, _settings(str(tmp_path)))

    result = coordinator.preflight_order(
        config=_Config(max_buys_per_hour=1),
        action="sell",
        coin="BTC/USD",
        client_order_id="cid-1",
        portfolio_value=1000.0,
        now_utc=NOW,
    )

    assert result.allowed is True
    assert result.reservation_id == "cid-1"
    assert len(backend.writes[0][0].buy_timestamps_utc or []) == 5


def test_allowed_buy_commits_exactly_one_reservation(tmp_path):
    backend = FakeBackend()
    coordinator = _coordinator(backend, _settings(str(tmp_path)))

    result = coordinator.preflight_order(
        config=_Config(),
        action="buy",
        coin="BTC/USD",
        client_order_id="cid-7",
        portfolio_value=1000.0,
        now_utc=NOW,
    )

    assert result.allowed is True
    assert result.reservation_id == "cid-7"
    assert len(backend.writes) == 1
    assert len(backend.writes[0][0].buy_timestamps_utc or []) == 1
    assert backend.snapshot.pending_client_order_id == "cid-7"


def test_reservation_conflict_denies_the_order(tmp_path):
    backend = FakeBackend(
        write_errors=[SafetyStoreConflict("lost the race")] * 4
    )
    coordinator = _coordinator(backend, _settings(str(tmp_path)))

    result = coordinator.preflight_order(
        config=_Config(),
        action="buy",
        coin="BTC/USD",
        client_order_id="cid-1",
        portfolio_value=1000.0,
        now_utc=NOW,
    )

    assert result.allowed is False
    assert result.reservation_id is None


# ---------------------------------------------------------------------------
# Coordinator: resolving a reservation
# ---------------------------------------------------------------------------
def test_complete_order_requires_the_matching_reservation(tmp_path):
    backend = FakeBackend(
        snapshot=_snapshot(RiskState(pending_client_order_id="cid-1"))
    )
    coordinator = _coordinator(backend, _settings(str(tmp_path)))

    with pytest.raises(SafetyStoreConflict):
        coordinator.complete_order("other-id", state=RiskState(), now_utc=NOW)

    snapshot = coordinator.complete_order(
        "cid-1",
        state=RiskState(consecutive_losses=1, anchor_value=1000.0),
        now_utc=NOW,
    )

    assert snapshot.pending_client_order_id is None
    assert snapshot.state.consecutive_losses == 1
    assert snapshot.state.anchor_value == 1000.0


def test_abort_known_rejection_keeps_the_counters(tmp_path):
    state = RiskState(pending_client_order_id="cid-1", consecutive_losses=3)
    backend = FakeBackend(snapshot=_snapshot(state))
    coordinator = _coordinator(backend, _settings(str(tmp_path)))

    snapshot = coordinator.abort_known_rejection("cid-1", now_utc=NOW)

    assert snapshot.pending_client_order_id is None
    assert snapshot.state.consecutive_losses == 3

    with pytest.raises(SafetyStoreConflict):
        coordinator.abort_known_rejection("cid-2", now_utc=NOW)


def test_restart_still_sees_the_pending_reservation(tmp_path):
    settings = _settings(str(tmp_path), enabled=False)
    write_risk_state(
        RiskState(pending_client_order_id="cid-42"),
        settings.risk_state_file,
        now_utc=NOW,
    )
    coordinator = SharedSafetyCoordinator(
        LocalFileSafetyBackend(settings), settings, environ={"DRY_RUN": "false"}
    )

    snapshot = coordinator.restore()
    result = coordinator.preflight_order(
        config=_Config(),
        action="sell",
        coin="BTC/USD",
        client_order_id="cid-43",
        portfolio_value=1000.0,
        now_utc=NOW + timedelta(seconds=1),
    )

    assert snapshot.pending_client_order_id == "cid-42"
    assert result.allowed is False
    assert "reservation" in result.reason


def test_activate_kill_switch_latches_the_backend(tmp_path):
    backend = FakeBackend()
    coordinator = _coordinator(backend, _settings(str(tmp_path)))

    coordinator.activate_kill_switch("manual drill", now_utc=NOW)

    assert backend.activations == ["manual drill"]
    assert coordinator.kill_switch_active() is True


def test_unknown_kill_switch_state_is_treated_as_active(tmp_path):
    coordinator = _coordinator(
        FakeBackend(kill_error=SafetyStoreError("store down")),
        _settings(str(tmp_path)),
    )

    assert coordinator.kill_switch_active() is True


# ---------------------------------------------------------------------------
# Coordinator: operational status
# ---------------------------------------------------------------------------
def test_disabled_store_reports_only_that_it_is_disabled(tmp_path):
    coordinator = _coordinator(
        FakeBackend(), _settings(str(tmp_path), enabled=False), dry_run=True
    )

    status = coordinator.status(now_utc=NOW)

    assert (status.enabled, status.store_up) == (0, 0)
    assert status.reason == "shared safety disabled"


def test_store_outage_is_reported_and_never_raises(tmp_path):
    coordinator = _coordinator(
        FakeBackend(read_error=SafetyStoreUnavailable("connection refused")),
        _settings(str(tmp_path)),
    )

    status = coordinator.status(now_utc=NOW)

    assert (status.enabled, status.store_up, status.state_present) == (1, 0, 0)
    assert "connection refused" in status.reason


def test_fresh_state_reports_every_gauge(tmp_path):
    coordinator = _coordinator(
        FakeBackend(snapshot=_snapshot(RiskState(pending_client_order_id="cid-1"))),
        _settings(str(tmp_path)),
    )

    status = coordinator.status(now_utc=NOW)

    assert (status.store_up, status.state_present, status.state_fresh) == (1, 1, 1)
    assert status.kill_switch_active == 0
    assert status.pending_order == 1
    assert "reservation" in status.reason


def test_stale_state_is_reported_not_raised(tmp_path):
    coordinator = _coordinator(
        FakeBackend(snapshot=_snapshot(updated_utc=NOW - timedelta(hours=2))),
        _settings(str(tmp_path)),
    )

    status = coordinator.status(now_utc=NOW)

    assert status.state_fresh == 0
    assert status.reason == "risk state stale"


def test_active_kill_switch_wins_the_status_reason(tmp_path):
    coordinator = _coordinator(
        FakeBackend(kill=KillSwitchSnapshot(True, "operator latch", NOW, True)),
        _settings(str(tmp_path)),
    )

    status = coordinator.status(now_utc=NOW)

    assert status.kill_switch_active == 1
    assert status.reason == "kill switch active: operator latch"


# ---------------------------------------------------------------------------
# RiskMirror and the bot-facing coordinator methods
# ---------------------------------------------------------------------------
def test_risk_mirror_round_trips_every_counter():
    state = RiskState(
        anchor_date=NOW.date(),
        anchor_value=123.45,
        consecutive_losses=3,
        buy_pause_until_utc=NOW + timedelta(minutes=5),
        buy_timestamps_utc=[NOW - timedelta(minutes=2)],
        last_sell_timestamps_utc={"BTC": NOW - timedelta(minutes=9)},
        unreadable=False,
        restored=True,
        pending_client_order_id="cid-9",
    )

    mirror = RiskMirror.from_state(state)
    restored = mirror.to_state()

    assert restored.anchor_date == NOW.date()
    assert restored.anchor_value == pytest.approx(123.45)
    assert restored.consecutive_losses == 3
    assert restored.buy_pause_until_utc == NOW + timedelta(minutes=5)
    assert restored.buy_timestamps_utc == [NOW - timedelta(minutes=2)]
    assert restored.last_sell_timestamps_utc == {"BTC": NOW - timedelta(minutes=9)}
    assert restored.pending_client_order_id == "cid-9"
    # ``unreadable``/``restored`` are process-local flags, never durable fields.
    assert restored.unreadable is False
    assert restored.restored is False


def test_risk_mirror_guardrail_state_matches_the_counters():
    mirror = RiskMirror.from_state(RiskState(
        anchor_value=200.0,
        buy_pause_until_utc=NOW + timedelta(minutes=1),
        buy_timestamps_utc=[NOW],
        unreadable=True,
    ))

    guardrail = mirror.guardrail_state()

    assert guardrail.daily_anchor_value == 200.0
    assert guardrail.buy_pause_until_utc == NOW + timedelta(minutes=1)
    assert guardrail.buy_timestamps_utc == [NOW]
    assert guardrail.risk_state_unreadable is True


def test_load_into_mirror_replaces_stale_local_counters(tmp_path):
    coordinator = _coordinator(
        FakeBackend(snapshot=_snapshot(RiskState(
            anchor_date=NOW.date(), anchor_value=99.0, consecutive_losses=2))),
        _settings(str(tmp_path)),
    )
    mirror = RiskMirror()
    mirror.consecutive_losses = 7

    snapshot = coordinator.load_into_mirror(mirror, now_utc=NOW)

    assert snapshot.revision == 7
    assert mirror.consecutive_losses == 2
    assert mirror.anchor_value == pytest.approx(99.0)
    assert mirror.restored is True


def test_load_into_mirror_refuses_unusable_state(tmp_path):
    coordinator = _coordinator(
        FakeBackend(read_error=SafetyStoreUnavailable("connection refused")),
        _settings(str(tmp_path)),
    )

    with pytest.raises(SafetyStoreUnavailable):
        coordinator.load_into_mirror(RiskMirror())


def test_stale_shared_state_blocks_a_live_restore_but_not_a_dry_run(tmp_path):
    backend = FakeBackend(snapshot=_snapshot(updated_utc=NOW - timedelta(hours=2)))
    live = _coordinator(backend, _settings(str(tmp_path)))
    with pytest.raises(SafetyStateStale):
        live.load_into_mirror(RiskMirror(), now_utc=NOW)

    paper = _coordinator(backend, _settings(str(tmp_path)), dry_run=True)
    snapshot = paper.load_into_mirror(RiskMirror(), now_utc=NOW)
    assert snapshot.stale is True


def test_persist_mirror_writes_the_local_mirror_counters(tmp_path):
    settings = _settings(str(tmp_path), enabled=False)
    backend = FakeBackend()
    coordinator = _coordinator(backend, settings)
    mirror = RiskMirror()
    mirror.anchor_value = 150.0
    mirror.consecutive_losses = 4

    snapshot = coordinator.persist_mirror(mirror)

    assert snapshot.revision == backend.snapshot.revision
    written = backend.writes[-1][0]
    assert written.anchor_value == pytest.approx(150.0)
    assert written.consecutive_losses == 4


def test_shared_mode_ignores_a_stale_mirror_instead_of_overwriting_the_row(tmp_path):
    """Another node may have spent the budget since this node last read it."""
    coordinator = _coordinator(
        FakeBackend(snapshot=_snapshot(RiskState(
            anchor_value=500.0, consecutive_losses=1,
            buy_timestamps_utc=[NOW - timedelta(minutes=3)]))),
        _settings(str(tmp_path)),
    )
    mirror = RiskMirror()
    mirror.anchor_value = 1.0
    mirror.consecutive_losses = 9

    snapshot = coordinator.persist_mirror(mirror)

    assert snapshot.state.anchor_value == pytest.approx(500.0)
    assert snapshot.state.consecutive_losses == 1
    assert snapshot.state.buy_timestamps_utc == [NOW - timedelta(minutes=3)]
    # The mirror becomes a view of the row, not the other way round.
    assert mirror.anchor_value == pytest.approx(500.0)
    assert mirror.consecutive_losses == 1


def test_set_daily_anchor_lets_only_the_first_writer_claim_it(tmp_path):
    coordinator = _coordinator(FakeBackend(), _settings(str(tmp_path)))
    first = RiskMirror()
    second = RiskMirror()
    second.consecutive_losses = 5

    assert coordinator.set_daily_anchor(first, 100.0, now_utc=NOW) is True
    assert coordinator.set_daily_anchor(second, 42.0, now_utc=NOW) is False

    assert first.anchor_date == NOW.date()
    assert second.anchor_date == NOW.date()
    assert second.anchor_value == pytest.approx(100.0)
    assert second.consecutive_losses == 0


def test_set_daily_anchor_is_a_no_op_for_the_same_utc_day(tmp_path):
    coordinator = _coordinator(
        FakeBackend(snapshot=_snapshot(RiskState(
            anchor_date=NOW.date(), anchor_value=100.0))),
        _settings(str(tmp_path)),
    )
    mirror = RiskMirror.from_state(RiskState(
        anchor_date=NOW.date(), anchor_value=100.0))

    claimed = coordinator.set_daily_anchor(mirror, 77.0, now_utc=NOW)

    assert claimed is False
    assert mirror.anchor_value == pytest.approx(100.0)


def test_register_buy_extends_the_hourly_budget_in_the_store(tmp_path):
    coordinator = _coordinator(FakeBackend(), _settings(str(tmp_path)))
    mirror = RiskMirror()

    coordinator.register_buy(mirror, now_utc=NOW)
    coordinator.register_buy(mirror, now_utc=NOW + timedelta(minutes=1))

    assert len(mirror.buy_timestamps_utc) == 2
    stored = coordinator.refresh(require_fresh=False).state
    assert stored.buy_timestamps_utc == [NOW, NOW + timedelta(minutes=1)]


def test_register_buy_drops_timestamps_outside_the_budget_window(tmp_path):
    coordinator = _coordinator(
        FakeBackend(snapshot=_snapshot(RiskState(
            buy_timestamps_utc=[NOW - timedelta(hours=3)]))),
        _settings(str(tmp_path)),
    )
    mirror = RiskMirror()

    coordinator.register_buy(mirror, now_utc=NOW)

    assert mirror.buy_timestamps_utc == [NOW]


def test_register_sell_records_the_coin_for_the_reentry_cooldown(tmp_path):
    coordinator = _coordinator(FakeBackend(), _settings(str(tmp_path)))
    mirror = RiskMirror()

    coordinator.register_sell(mirror, "btc", now_utc=NOW)

    assert mirror.last_sell_timestamps_utc == {"BTC": NOW}
    stored = coordinator.refresh(require_fresh=False).state
    assert stored.last_sell_timestamps_utc == {"BTC": NOW}


def test_record_close_result_writes_only_the_loss_streak(tmp_path):
    coordinator = _coordinator(
        FakeBackend(snapshot=_snapshot(RiskState(
            anchor_value=500.0, buy_timestamps_utc=[NOW - timedelta(minutes=1)]))),
        _settings(str(tmp_path)),
    )
    mirror = RiskMirror()
    mirror.anchor_value = 1.0

    coordinator.record_close_result(
        mirror,
        consecutive_losses=2,
        buy_pause_until_utc=NOW + timedelta(minutes=3),
    )

    assert mirror.consecutive_losses == 2
    assert mirror.buy_pause_until_utc == NOW + timedelta(minutes=3)
    # A close on one node must not roll back another node's budget.
    assert mirror.anchor_value == pytest.approx(500.0)
    assert mirror.buy_timestamps_utc == [NOW - timedelta(minutes=1)]


def test_persist_mirror_survives_a_concurrent_writer(tmp_path):
    """The first compare-and-swap loses, the retry re-reads the row and wins."""

    class _RacingBackend(FakeBackend):
        def __init__(self) -> None:
            super().__init__()
            self._raced = False

        def read_risk(self) -> SafetyStoreSnapshot:
            snapshot = super().read_risk()
            if not self._raced:
                self._raced = True
                self.snapshot = _snapshot(
                    replace(self.snapshot.state, consecutive_losses=1),
                    self.snapshot.revision + 1,
                )
            return snapshot

    backend = _RacingBackend()
    coordinator = _coordinator(backend, _settings(str(tmp_path), cas_retries=1))
    mirror = RiskMirror()

    snapshot = coordinator.persist_mirror(mirror)

    assert snapshot.revision == backend.snapshot.revision
    assert len(backend.writes) == 1
    assert mirror.consecutive_losses == 1


def test_persist_mirror_gives_up_after_the_retry_limit(tmp_path):
    class _AlwaysConflict(FakeBackend):
        def read_risk(self) -> SafetyStoreSnapshot:
            snapshot = super().read_risk()
            self.snapshot = _snapshot(snapshot.state, snapshot.revision + 1)
            return snapshot

    backend = _AlwaysConflict()
    coordinator = _coordinator(backend, _settings(str(tmp_path), cas_retries=1))

    with pytest.raises(SafetyStoreConflict):
        coordinator.persist_mirror(RiskMirror())

    assert backend.writes == []


def test_reservation_already_consumed_the_hourly_slot(tmp_path):
    state = RiskState(pending_client_order_id="cid-1",
                      buy_timestamps_utc=[NOW])
    backend = FakeBackend(snapshot=_snapshot(state))
    coordinator = _coordinator(backend, _settings(str(tmp_path)))
    mirror = RiskMirror.from_state(backend.snapshot.state)

    coordinator.register_buy(mirror, now_utc=NOW + timedelta(seconds=1))

    # The preflight reservation already spent this order's slot, so the
    # confirmed fill must not charge the hourly budget a second time.
    assert mirror.buy_timestamps_utc == [NOW]
    assert backend.snapshot.state.buy_timestamps_utc == [NOW]
    assert not backend.writes


def test_without_a_reservation_the_slot_is_charged_locally(tmp_path):
    settings = _settings(str(tmp_path), enabled=False)
    backend = FakeBackend(snapshot=_snapshot(RiskState()))
    coordinator = _coordinator(backend, settings)
    mirror = RiskMirror()

    coordinator.register_buy(mirror, now_utc=NOW)

    assert mirror.buy_timestamps_utc == [NOW]
    assert len(backend.writes) == 1


# ---------------------------------------------------------------------------
# Readiness probes: reachability, schema, and the non-authorising read
# ---------------------------------------------------------------------------
def test_disabled_store_reports_no_reachability_problem(tmp_path):
    settings = _settings(str(tmp_path), enabled=False)
    backend = FakeBackend(kill_error=SafetyStoreUnavailable("not configured"))
    coordinator = _coordinator(backend, settings)

    up, reason = coordinator.store_reachable()

    assert up is True
    assert reason == "shared safety disabled"
    # Nothing was probed, so a disabled process never touches a store it
    # deliberately does not use.
    assert backend.reads == 0


def test_kill_switch_read_failure_is_reported_as_unreachable(tmp_path):
    settings = _settings(str(tmp_path))
    backend = FakeBackend(
        kill_error=SafetyStoreUnavailable("shared store is unreachable")
    )
    coordinator = _coordinator(backend, settings)

    up, reason = coordinator.store_reachable()

    assert up is False
    assert reason == "shared store is unreachable"


def test_local_backend_needs_no_schema(tmp_path):
    settings = _settings(str(tmp_path))
    coordinator = _coordinator(LocalFileSafetyBackend(settings), settings)

    ready, reason = coordinator.schema_ready()

    assert ready is True
    assert reason == "backend needs no schema"


def test_missing_safety_tables_are_named(tmp_path):
    store = _FakeRiskStore(missing=["safety_orders_v1", "safety_kill_switch_v1"])
    backend = _pg_backend(tmp_path, store)
    coordinator = _coordinator(backend, _settings(str(tmp_path)))

    ready, reason = coordinator.schema_ready()

    assert ready is False
    assert reason == (
        "missing table(s): safety_orders_v1, safety_kill_switch_v1"
    )


def test_complete_schema_is_ready(tmp_path):
    backend = _pg_backend(tmp_path, _FakeRiskStore(missing=[]))
    coordinator = _coordinator(backend, _settings(str(tmp_path)))

    ready, reason = coordinator.schema_ready()

    assert ready is True
    assert reason == "safety schema present"


def test_schema_probe_failure_is_an_outage_not_a_missing_table(tmp_path):
    store = _FakeRiskStore(
        tables_error=store_module.DatabaseError("connection reset by peer")
    )
    backend = _pg_backend(tmp_path, store)
    coordinator = _coordinator(backend, _settings(str(tmp_path)))

    ready, reason = coordinator.schema_ready()

    assert ready is False
    assert reason == "connection reset by peer"


def test_absent_shared_row_is_a_distinct_error(tmp_path):
    backend = _pg_backend(
        tmp_path,
        _FakeRiskStore(risk_error=store_module.NotFound("risk state not found")),
    )

    with pytest.raises(safety.SafetyStateMissing) as raised:
        backend.read_risk()

    assert "manage_shared_safety_store" in str(raised.value)


def test_read_snapshot_reports_staleness_instead_of_raising(tmp_path):
    settings = _settings(str(tmp_path), max_age=60)
    backend = FakeBackend(
        _snapshot(RiskState(), updated_utc=NOW - timedelta(seconds=120))
    )
    coordinator = _coordinator(backend, settings)

    snapshot = coordinator.read_snapshot(now_utc=NOW)

    assert snapshot.stale is True
    assert snapshot.unreadable is False
    # The authorising read still refuses the same snapshot.
    with pytest.raises(SafetyStateStale):
        coordinator.refresh(now_utc=NOW)


def test_read_snapshot_surfaces_an_unreadable_state(tmp_path):
    settings = _settings(str(tmp_path))
    backend = FakeBackend(_snapshot(None, updated_utc=None, unreadable=True))
    coordinator = _coordinator(backend, settings)

    snapshot = coordinator.read_snapshot(now_utc=NOW)

    assert snapshot.unreadable is True
    assert snapshot.state.restored is False
    with pytest.raises(SafetyStoreError):
        coordinator.refresh(now_utc=NOW)


def test_absent_shared_row_is_reported_as_store_up(tmp_path):
    """A missing row is a seeding problem, not an outage - and must not look like one."""
    backend = _pg_backend(
        tmp_path,
        _FakeRiskStore(
            risk_error=store_module.NotFound("risk state not found"),
            kill=store_module.KillSwitchRecord(False, "clear", NOW),
        ),
    )
    coordinator = _coordinator(backend, _settings(str(tmp_path)))

    status = coordinator.status(now_utc=NOW)

    assert (status.enabled, status.store_up) == (1, 1)
    assert (status.state_present, status.state_fresh) == (0, 0)
    assert "manage_shared_safety_store" in status.reason


# ---------------------------------------------------------------------------
# Operator-only maintenance: seeding, schema init and releasing the switch
# ---------------------------------------------------------------------------
def test_seed_creates_the_row_from_a_reconciled_local_state(tmp_path):
    store = _FakeRiskStore(
        risk_error=store_module.NotFound("risk state not found"),
        kill=store_module.KillSwitchRecord(False, "clear", NOW),
    )
    backend = _pg_backend(tmp_path, store)
    coordinator = _coordinator(backend, _settings(str(tmp_path)))
    state = RiskState(anchor_date=NOW.date(), anchor_value=1000.0,
                      consecutive_losses=2)

    snapshot = coordinator.seed(state, now_utc=NOW)

    assert snapshot.revision == 1
    # expected_version 0 is the compare-and-swap token that means "insert": a
    # seed can create the row and can never overwrite one.
    assert len(store.saved) == 1
    payload, expected_version = store.saved[0]
    assert expected_version == 0
    assert payload["daily_anchor_value"] == 1000.0
    assert payload["consecutive_losses"] == 2
    assert payload["updated_utc"] == NOW.strftime(TIMESTAMP_FORMAT)
    assert snapshot.state.anchor_value == 1000.0
    assert snapshot.state.consecutive_losses == 2


def test_seed_never_replaces_an_existing_row(tmp_path):
    store = _FakeRiskStore(
        risk=store_module.RiskSnapshot(
            4, risk_state_to_payload(RiskState(anchor_value=999.0), now_utc=NOW)),
        kill=store_module.KillSwitchRecord(False, "clear", NOW),
    )
    backend = _pg_backend(tmp_path, store)
    coordinator = _coordinator(backend, _settings(str(tmp_path)))

    with pytest.raises(SafetyStoreConflict):
        coordinator.seed(RiskState(anchor_value=1.0), now_utc=NOW)

    assert store.saved == []


def test_seed_is_refused_on_the_host_local_backend(tmp_path):
    """The Pi profile has no shared row: a local file is not seeded here."""
    settings = _settings(str(tmp_path), enabled=False)
    backend = LocalFileSafetyBackend(settings)
    coordinator = _coordinator(backend, settings)

    with pytest.raises(SafetyStoreError):
        coordinator.seed(RiskState(), now_utc=NOW)


def test_initialize_schema_creates_the_tables_once(tmp_path):
    store = _FakeRiskStore(
        missing=["safety_orders_v1", "safety_risk_v1"],
        kill=store_module.KillSwitchRecord(False, "clear", NOW),
    )
    backend = _pg_backend(tmp_path, store)
    coordinator = _coordinator(backend, _settings(str(tmp_path)))

    ready, detail = coordinator.schema_ready()
    assert ready is False
    assert "safety_orders_v1, safety_risk_v1" in detail

    coordinator.initialize_schema()

    assert store.initialized == 1


def test_initialize_schema_is_refused_on_the_host_local_backend(tmp_path):
    settings = _settings(str(tmp_path), enabled=False)
    coordinator = _coordinator(LocalFileSafetyBackend(settings), settings)

    with pytest.raises(SafetyStoreError):
        coordinator.initialize_schema()


def test_initialize_schema_reports_a_store_outage(tmp_path):
    store = _FakeRiskStore(
        initialize_error=store_module.DatabaseError("permission denied"),
        kill=store_module.KillSwitchRecord(False, "clear", NOW),
    )
    backend = _pg_backend(tmp_path, store)

    with pytest.raises(SafetyStoreUnavailable):
        backend.initialize_schema()


def test_clear_kill_switch_releases_the_shared_latch(tmp_path):
    store = _FakeRiskStore(
        risk=store_module.RiskSnapshot(
            4, risk_state_to_payload(RiskState(), now_utc=NOW)),
        kill=store_module.KillSwitchRecord(True, "uncertain order", NOW),
    )
    backend = _pg_backend(tmp_path, store)
    coordinator = _coordinator(backend, _settings(str(tmp_path)))

    released = coordinator.clear_kill_switch("reconciled with the exchange",
                                             now_utc=NOW)

    assert (released.active, released.reason) == (False, "reconciled with the exchange")
    assert coordinator.kill_switch_active() is False


def test_clear_kill_switch_is_refused_on_the_host_local_backend(tmp_path):
    """The local switch is the marker file; no second deletion path is invented."""
    settings = _settings(str(tmp_path), enabled=False)
    coordinator = _coordinator(LocalFileSafetyBackend(settings), settings)

    with pytest.raises(SafetyStoreError) as caught:
        coordinator.clear_kill_switch("because", now_utc=NOW)
    assert settings.kill_switch_file in str(caught.value)


def test_clear_kill_switch_reports_a_store_outage(tmp_path):
    store = _FakeRiskStore(
        kill=store_module.KillSwitchRecord(True, "uncertain order", NOW),
        clear_error=store_module.DatabaseError("connection lost"),
    )
    backend = _pg_backend(tmp_path, store)

    with pytest.raises(SafetyStoreUnavailable):
        backend.clear_kill_switch("because", now_utc=NOW)
