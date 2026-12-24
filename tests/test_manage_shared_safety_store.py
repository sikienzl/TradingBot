"""Tests for the shared-safety store management command.

The command is the only supported way to change state that every node acts on,
so the tests pin the two properties that matter: it can never act on the wrong
store, and it never performs a destructive change without an explicit
operator decision. No PostgreSQL is involved - the coordinator is replaced by a
recording fake, and the real backend is exercised in
``tests/test_shared_safety_store.py``.
"""
from __future__ import annotations

import argparse
import ast
import builtins
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import scripts.manage_shared_safety_store as manage
from src.risk_state import RiskState, write_risk_state
from src.shared_safety_config import SharedSafetySettings
from src.shared_safety_health import SharedSafetyHealth, write_health_marker
from src.shared_safety_store import (
    KillSwitchSnapshot,
    SafetyStateMissing,
    SafetyStoreConflict,
    SafetyStoreSnapshot,
    SafetyStoreUnavailable,
)

NOW = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)

#: Environment keys the shared-safety loader and the readiness config read.
_OPTIONAL_KEYS = (
    "TRADING_CLUSTER_SHARED_SAFETY_ENABLED",
    "TRADING_CLUSTER_SHARED_SAFETY_MODE",
    "TRADING_CLUSTER_SHARED_SAFETY_SCHEMA",
    "TRADING_CLUSTER_SHARED_SAFETY_MAX_AGE_SECONDS",
    "TRADING_CLUSTER_SHARED_SAFETY_CONNECT_TIMEOUT_SECONDS",
    "TRADING_CLUSTER_SHARED_SAFETY_CAS_RETRIES",
    "TRADING_CLUSTER_SHARED_SAFETY_HEALTH_FILE",
    "TRADING_CLUSTER_EXECUTION_LEASE_ENABLED",
    "TRADING_CLUSTER_EXECUTION_LEASE_DATABASE_URL",
    "TRADING_EXECUTION_ACCOUNT_ID",
    "TRADING_RISK_STATE_FILE",
    "TRADING_KILL_SWITCH_FILE",
    "TRADING_HEALTH_METRICS_FILE",
    "DRY_RUN",
    "EXCHANGE_NAME",
)


def _clear_env(monkeypatch) -> None:
    for key in _OPTIONAL_KEYS:
        monkeypatch.delenv(key, raising=False)


def _cluster_env(monkeypatch, tmp_path) -> None:
    """A valid cluster configuration, so the shared store is the authority."""
    _clear_env(monkeypatch)
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("TRADING_CLUSTER_SHARED_SAFETY_ENABLED", "true")
    monkeypatch.setenv("TRADING_CLUSTER_EXECUTION_LEASE_ENABLED", "true")
    monkeypatch.setenv(
        "TRADING_CLUSTER_EXECUTION_LEASE_DATABASE_URL",
        "postgresql://user@db.example:5432/trading",
    )
    monkeypatch.setenv("TRADING_EXECUTION_ACCOUNT_ID", "acct-1")
    monkeypatch.setenv(
        "TRADING_CLUSTER_SHARED_SAFETY_HEALTH_FILE",
        f"{tmp_path}/shared_safety.env",
    )
    monkeypatch.setenv("TRADING_RISK_STATE_FILE", f"{tmp_path}/risk_state.json")


def _settings(tmp_path, **overrides) -> SharedSafetySettings:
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
        "health_file": f"{tmp_path}/shared_safety.env",
        "risk_state_file": f"{tmp_path}/risk_state.json",
        "kill_switch_file": f"{tmp_path}/kill_switch",
    }
    values.update(overrides)
    return SharedSafetySettings(**values)


def _snapshot(tmp_path, state: RiskState | None = None, *, revision: int = 4,
              updated_utc: datetime | None = NOW, pending: str | None = None,
              unreadable: bool = False) -> SafetyStoreSnapshot:
    loaded = RiskState() if state is None else state
    loaded.restored = updated_utc is not None
    loaded.pending_client_order_id = pending
    return SafetyStoreSnapshot(
        state=loaded, revision=revision, updated_utc=updated_utc,
        pending_client_order_id=pending, unreadable=unreadable)


@dataclass
class FakeCoordinator:
    """Records what the command asked for, and returns canned store answers."""

    settings: SharedSafetySettings
    snapshot: SafetyStoreSnapshot | None = None
    switch: KillSwitchSnapshot = field(
        default_factory=lambda: KillSwitchSnapshot(False, "", NOW, True))
    read_error: Exception | None = None
    seed_error: Exception | None = None
    clear_error: Exception | None = None
    reachable: tuple[bool, str] = (True, "shared store reachable")
    schema: tuple[bool, str] = (True, "safety schema present")
    schema_ready_before_init: tuple[bool, str] = (False, "missing table(s): safety_risk_v1")
    init_error: Exception | None = None
    calls: list[str] = field(default_factory=list)
    seeded: list[RiskState] = field(default_factory=list)
    latched: list[str] = field(default_factory=list)
    cleared: list[str] = field(default_factory=list)
    released: list[str] = field(default_factory=list)

    def store_reachable(self) -> tuple[bool, str]:
        return self.reachable

    def schema_ready(self) -> tuple[bool, str]:
        return self.schema if self.schema[0] else self.schema_ready_before_init

    def kill_switch_snapshot(self) -> KillSwitchSnapshot:
        return self.switch

    def read_snapshot(self, *, require_fresh: bool = True,
                      now_utc: datetime | None = None) -> SafetyStoreSnapshot:
        self.calls.append(f"read_snapshot(require_fresh={require_fresh})")
        if self.read_error is not None:
            raise self.read_error
        assert self.snapshot is not None
        return self.snapshot

    def initialize_schema(self) -> None:
        self.calls.append("initialize_schema")
        if self.init_error is not None:
            raise self.init_error
        self.schema = (True, "safety schema present")

    def seed(self, state: RiskState, *, now_utc: datetime | None = None):
        self.calls.append("seed")
        if self.seed_error is not None:
            raise self.seed_error
        self.seeded.append(state)
        return _snapshot(
            "", state, revision=1, updated_utc=now_utc or NOW,
            pending=state.pending_client_order_id)

    def activate_kill_switch(self, reason: str, *,
                             now_utc: datetime | None = None) -> None:
        self.calls.append("activate_kill_switch")
        self.latched.append(reason)
        self.switch = KillSwitchSnapshot(True, reason, now_utc or NOW, True)

    def clear_kill_switch(self, reason: str, *, now_utc: datetime | None = None):
        self.calls.append("clear_kill_switch")
        if self.clear_error is not None:
            raise self.clear_error
        self.cleared.append(reason)
        self.switch = KillSwitchSnapshot(False, reason, now_utc or NOW, True)
        return self.switch

    def abort_known_rejection(self, client_order_id: str, *,
                              now_utc: datetime | None = None):
        self.calls.append(f"abort_known_rejection({client_order_id})")
        self.released.append(client_order_id)
        assert self.snapshot is not None
        self.snapshot = _snapshot("", self.snapshot.state, pending=None)
        return self.snapshot


def _patch_coordinator(monkeypatch, fake: FakeCoordinator) -> None:
    monkeypatch.setattr(manage, "build_coordinator", lambda args: fake)
    monkeypatch.setattr(manage, "load_dotenv", lambda *a, **k: None)


def _args(**overrides) -> argparse.Namespace:
    values = {"mode": None, "yes": True}
    values.update(overrides)
    return argparse.Namespace(**values)


# ---------------------------------------------------------------------------
# The store is resolved from the bot's own configuration, never guessed
# ---------------------------------------------------------------------------
def test_a_single_node_profile_is_refused(monkeypatch, tmp_path, capsys):
    """Pi/x86-64: the risk state is a local file and there is nothing to manage."""
    _clear_env(monkeypatch)
    monkeypatch.setattr(manage, "load_dotenv", lambda *a, **k: None)

    assert manage.main(["status"]) == 1
    err = capsys.readouterr().err
    assert "REFUSED" in err
    assert "TRADING_CLUSTER_SHARED_SAFETY_ENABLED" in err


def test_a_broken_shared_configuration_is_refused(monkeypatch, tmp_path, capsys):
    """Enabled but unusable: the command must not fall back to local files."""
    _clear_env(monkeypatch)
    monkeypatch.setenv("TRADING_CLUSTER_SHARED_SAFETY_ENABLED", "true")
    monkeypatch.setattr(manage, "load_dotenv", lambda *a, **k: None)

    assert manage.main(["latch", "--reason", "manual"]) == 1
    assert "lease" in capsys.readouterr().err


def test_settings_come_from_the_readiness_configuration(tmp_path):
    """Readiness and this command must describe the same store."""
    from src.live_staging_readiness import safety_config_from_env
    from src.shared_safety_config import load_shared_safety_settings

    config = safety_config_from_env()
    assert {"dry_run", "exchange_name", "risk_state_file", "kill_switch_file",
            "cluster_execution_lease_enabled",
            "cluster_execution_lease_database_url",
            "execution_account_id"} <= set(vars(config))
    assert load_shared_safety_settings(config).enabled is False


def test_mode_override_selects_another_scope(monkeypatch, tmp_path):
    """A paper shadow process is managed without touching the live scope."""
    _cluster_env(monkeypatch, tmp_path)
    monkeypatch.setattr(manage, "load_dotenv", lambda *a, **k: None)

    settings = manage._settings(_args(mode="paper"))

    assert settings.mode == "paper"
    assert settings.account_id == "acct-1"
    assert settings.schema == "trading_safety"


def test_the_command_never_reaches_the_exchange(monkeypatch, tmp_path):
    """Auditing the store must not be able to place, cancel or retry an order."""
    tree = ast.parse(
        Path("scripts/manage_shared_safety_store.py").read_text(encoding="utf-8"))
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
        elif isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
    forbidden = ("execution_service", "order_submission", "kraken_interface",
                 "trading_bot", "portfolio")
    assert not [name for name in modules if any(part in name for part in forbidden)]


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------
def test_status_prints_state_switch_and_monitoring(monkeypatch, tmp_path, capsys):
    settings = _settings(tmp_path)
    write_health_marker(settings.health_file, SharedSafetyHealth(
        enabled=1, store_up=1, status_present=1, state_present=1, state_fresh=1,
        kill_switch_active=0, pending_order=0, checked_at=NOW - timedelta(seconds=120),
        reason="shared store reachable"))
    fake = FakeCoordinator(
        settings,
        snapshot=_snapshot(
            tmp_path,
            RiskState(anchor_date=NOW.date(), anchor_value=1000.0,
                      consecutive_losses=1,
                              buy_timestamps_utc=[NOW - timedelta(minutes=5)]),
        ),
    )
    _patch_coordinator(monkeypatch, fake)

    assert manage.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "schema trading_safety" in out
    assert "account=acct-1 mode=live venue=kraken" in out
    assert "risk state: revision 4" in out
    assert "daily anchor: 2026-12-24 at 1000.00" in out
    assert "BUY budget entries: 1" in out
    assert "kill switch: clear" in out
    assert "monitoring marker:" in out
    assert "verdict: ok" in out


def test_status_exits_nonzero_when_the_switch_is_active(monkeypatch, tmp_path, capsys):
    fake = FakeCoordinator(
        _settings(tmp_path),
        snapshot=_snapshot(tmp_path),
        switch=KillSwitchSnapshot(True, "uncertain order outcome", NOW, True),
    )
    _patch_coordinator(monkeypatch, fake)

    assert manage.main(["status"]) == 1
    out = capsys.readouterr().out
    assert "kill switch: ACTIVE (uncertain order outcome)" in out
    assert "every node blocks new orders" in out
    assert "verdict: kill switch active" in out


def test_status_reports_an_absent_row_as_a_seeding_problem(monkeypatch, tmp_path, capsys):
    fake = FakeCoordinator(
        _settings(tmp_path),
        read_error=SafetyStateMissing(
            "Shared risk state row is missing; seed it with "
            "scripts/manage_shared_safety_store.py"),
    )
    _patch_coordinator(monkeypatch, fake)

    assert manage.main(["status"]) == 1
    out = capsys.readouterr().out
    assert "risk state: Shared risk state row is missing" in out
    assert "verdict: Shared risk state row is missing" in out


def test_status_reports_an_outage_without_crashing(monkeypatch, tmp_path, capsys):
    fake = FakeCoordinator(
        _settings(tmp_path),
        reachable=(False, "PostgreSQL operation failed; outcome may be unknown"),
        schema=(False, "PostgreSQL operation failed; outcome may be unknown"),
        read_error=SafetyStoreUnavailable("PostgreSQL operation failed"),
        switch=KillSwitchSnapshot(True, "kill switch state unknown: boom", None, False),
    )
    _patch_coordinator(monkeypatch, fake)

    assert manage.main(["status"]) == 1
    out = capsys.readouterr().out
    assert "store reachable: no" in out
    assert "safety schema: incomplete" in out
    assert "kill switch: UNKNOWN" in out
    assert "monitoring marker: absent or unreadable" in out


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------
def test_init_creates_the_schema_and_never_a_risk_row(monkeypatch, tmp_path, capsys):
    fake = FakeCoordinator(_settings(tmp_path))
    _patch_coordinator(monkeypatch, fake)

    assert manage.main(["--yes", "init"]) == 0
    assert fake.calls == ["initialize_schema"]
    out = capsys.readouterr().out
    assert "safety schema: ready" in out
    assert "No risk state row was created" in out


def test_init_reports_an_incomplete_schema(monkeypatch, tmp_path, capsys):
    fake = FakeCoordinator(_settings(tmp_path),
                           init_error=SafetyStoreUnavailable("permission denied"))
    _patch_coordinator(monkeypatch, fake)

    with pytest.raises(SafetyStoreUnavailable):
        manage.command_init(_args())


# ---------------------------------------------------------------------------
# seed
# ---------------------------------------------------------------------------
def test_seed_refuses_a_missing_local_state(monkeypatch, tmp_path, capsys):
    _cluster_env(monkeypatch, tmp_path)
    monkeypatch.setattr(manage, "load_dotenv", lambda *a, **k: None)
    fake = FakeCoordinator(_settings(tmp_path))
    _patch_coordinator(monkeypatch, fake)

    assert manage.main(["seed", "--risk-state-file", f"{tmp_path}/absent.json"]) == 1
    assert "does not exist" in capsys.readouterr().err
    assert fake.seeded == []


def test_seed_refuses_an_unreadable_local_state(monkeypatch, tmp_path, capsys):
    _cluster_env(monkeypatch, tmp_path)
    monkeypatch.setattr(manage, "load_dotenv", lambda *a, **k: None)
    broken = tmp_path / "broken.json"
    broken.write_text('{"version": 1, "consecutive_losses": ', encoding="utf-8")
    fake = FakeCoordinator(_settings(tmp_path))
    _patch_coordinator(monkeypatch, fake)

    assert manage.main(["seed", "--risk-state-file", str(broken)]) == 1
    assert "unreadable" in capsys.readouterr().err
    assert fake.seeded == []


def test_seed_refuses_a_stale_local_state_until_it_is_acknowledged(
    monkeypatch, tmp_path, capsys
):
    _cluster_env(monkeypatch, tmp_path)
    monkeypatch.setattr(manage, "load_dotenv", lambda *a, **k: None)
    old = tmp_path / "old.json"
    write_risk_state(RiskState(anchor_value=500.0), str(old),
                     now_utc=NOW - timedelta(hours=3))
    fake = FakeCoordinator(_settings(tmp_path))
    _patch_coordinator(monkeypatch, fake)

    assert manage.main(["seed", "--risk-state-file", str(old)]) == 1
    assert "old" in capsys.readouterr().err
    assert fake.seeded == []

    assert manage.main(
        ["--yes", "seed", "--risk-state-file", str(old), "--allow-stale"]) == 0
    assert len(fake.seeded) == 1
    assert fake.seeded[0].anchor_value == 500.0


def test_neutral_seed_requires_an_explicit_acknowledgement(monkeypatch, tmp_path, capsys):
    _cluster_env(monkeypatch, tmp_path)
    monkeypatch.setattr(manage, "load_dotenv", lambda *a, **k: None)
    fake = FakeCoordinator(_settings(tmp_path))
    _patch_coordinator(monkeypatch, fake)

    assert manage.main(["seed", "--neutral"]) == 1
    assert "--confirm-neutral" in capsys.readouterr().err
    assert fake.seeded == []

    assert manage.main(
        ["--yes", "seed", "--neutral", "--confirm-neutral", "--anchor-value", "1200"]
    ) == 0
    assert fake.seeded[0].anchor_value == 1200.0


def test_seed_reports_a_race_against_another_operator(monkeypatch, tmp_path, capsys):
    fake = FakeCoordinator(_settings(tmp_path),
                           seed_error=SafetyStoreConflict(
                               "Shared risk state already exists; seeding never "
                               "replaces it"))
    _patch_coordinator(monkeypatch, fake)

    with pytest.raises(SafetyStoreConflict):
        manage.command_seed(_args(neutral=True, confirm_neutral=True,
                                  anchor_value=0.0, risk_state_file=None,
                                  allow_stale=False))


# ---------------------------------------------------------------------------
# latch / clear / release-pending
# ---------------------------------------------------------------------------
def test_latch_engages_the_shared_switch(monkeypatch, tmp_path, capsys):
    fake = FakeCoordinator(_settings(tmp_path))
    _patch_coordinator(monkeypatch, fake)

    assert manage.main(["--yes", "latch", "--reason", "manual hold for maintenance"]) == 0
    assert fake.latched == ["manual hold for maintenance"]
    out = capsys.readouterr().out
    assert "kill switch: ACTIVE (manual hold for maintenance)" in out
    assert "New orders are blocked on every node" in out


def test_latch_clear_and_release_require_a_reason(monkeypatch):
    monkeypatch.setattr(manage, "load_dotenv", lambda *a, **k: None)
    for argv in (["latch"], ["clear"], ["release-pending", "--client-order-id", "x"]):
        with pytest.raises(SystemExit) as caught:
            manage.build_parser().parse_args(argv)
        assert caught.value.code == 2


def test_clear_is_a_no_op_when_the_switch_is_already_clear(
    monkeypatch, tmp_path, capsys
):
    fake = FakeCoordinator(_settings(tmp_path))
    _patch_coordinator(monkeypatch, fake)

    assert manage.main(["clear", "--reason", "nothing to do"]) == 0
    assert fake.cleared == []
    assert "already clear" in capsys.readouterr().out


def test_clear_refuses_when_the_switch_state_is_unknown(monkeypatch, tmp_path, capsys):
    fake = FakeCoordinator(
        _settings(tmp_path),
        switch=KillSwitchSnapshot(True, "kill switch state unknown: outage",
                                  None, False),
    )
    _patch_coordinator(monkeypatch, fake)

    assert manage.main(["clear", "--reason", "please"]) == 1
    assert "cannot be read" in capsys.readouterr().err
    assert fake.cleared == []


def test_clear_releases_the_latch_with_the_reason_of_the_release(
    monkeypatch, tmp_path, capsys
):
    fake = FakeCoordinator(
        _settings(tmp_path),
        switch=KillSwitchSnapshot(True, "uncertain order outcome", NOW, True),
    )
    _patch_coordinator(monkeypatch, fake)

    assert manage.main(["--yes", "clear", "--reason", "order reconciled, no fill"]) == 0
    assert fake.cleared == ["order reconciled, no fill"]
    out = capsys.readouterr().out
    assert "kill switch: clear" in out
    assert "execution lease" in out


def test_release_pending_requires_the_id_the_store_holds(monkeypatch, tmp_path, capsys):
    fake = FakeCoordinator(
        _settings(tmp_path),
        snapshot=_snapshot(tmp_path, pending="cid-77"),
    )
    _patch_coordinator(monkeypatch, fake)

    assert manage.main(["release-pending", "--client-order-id", "cid-99",
                        "--reason", "wrong id"]) == 1
    err = capsys.readouterr().err
    assert "the pending reservation is cid-77" in err
    assert fake.released == []


def test_release_pending_is_a_no_op_without_a_reservation(monkeypatch, tmp_path, capsys):
    fake = FakeCoordinator(_settings(tmp_path), snapshot=_snapshot(tmp_path))
    _patch_coordinator(monkeypatch, fake)

    assert manage.main(["release-pending", "--client-order-id", "cid-1",
                        "--reason", "nothing pending"]) == 0
    assert "no order reservation is pending" in capsys.readouterr().out
    assert fake.released == []


def test_release_pending_frees_the_reservation_it_reconciled(
    monkeypatch, tmp_path, capsys
):
    fake = FakeCoordinator(
        _settings(tmp_path),
        snapshot=_snapshot(tmp_path, pending="cid-77"),
    )
    _patch_coordinator(monkeypatch, fake)

    assert manage.main(["--yes", "release-pending", "--client-order-id", "cid-77",
                        "--reason", "exchange reports the order was rejected"]) == 0
    assert fake.released == ["cid-77"]
    out = capsys.readouterr().out
    assert "released reservation cid-77" in out
    assert "pending reservation: -" in out


# ---------------------------------------------------------------------------
# Every state change needs an operator decision
# ---------------------------------------------------------------------------
def test_state_changes_need_yes_when_there_is_no_terminal(monkeypatch, tmp_path):
    fake = FakeCoordinator(
        _settings(tmp_path),
        switch=KillSwitchSnapshot(True, "uncertain order outcome", NOW, True),
    )
    _patch_coordinator(monkeypatch, fake)
    monkeypatch.setattr(manage.sys, "stdin", _NotATerminal())

    for argv in (["init"], ["latch", "--reason", "x"], ["clear", "--reason", "x"]):
        with pytest.raises(manage.CliError) as caught:
            manage._dispatch(_command_args(argv))
        assert "--yes" in str(caught.value)
    assert fake.calls == []


class _NotATerminal:
    def isatty(self) -> bool:
        return False


class _Terminal(_NotATerminal):
    def isatty(self) -> bool:
        return True


def test_declining_the_prompt_changes_nothing(monkeypatch, tmp_path):
    fake = FakeCoordinator(_settings(tmp_path))
    _patch_coordinator(monkeypatch, fake)
    monkeypatch.setattr(manage.sys, "stdin", _Terminal())
    monkeypatch.setattr(builtins, "input", lambda prompt: "n")

    with pytest.raises(manage.CliError):
        manage.command_latch(_args(yes=False, reason="maybe"))
    assert fake.latched == []


def test_answering_the_prompt_yes_performs_the_change(monkeypatch, tmp_path):
    fake = FakeCoordinator(_settings(tmp_path))
    _patch_coordinator(monkeypatch, fake)
    monkeypatch.setattr(manage.sys, "stdin", _Terminal())
    monkeypatch.setattr(builtins, "input", lambda prompt: "y")

    assert manage.command_latch(_args(yes=False, reason="reconciled outage")) == 0
    assert fake.latched == ["reconciled outage"]


def _command_args(argv: list[str]) -> argparse.Namespace:
    return manage.build_parser().parse_args(argv)


def test_read_only_status_never_asks_for_confirmation(monkeypatch, tmp_path):
    fake = FakeCoordinator(_settings(tmp_path), snapshot=_snapshot(tmp_path))
    _patch_coordinator(monkeypatch, fake)
    monkeypatch.setattr(builtins, "input",
                        lambda prompt: pytest.fail("status asked a question"))

    assert manage._dispatch(_command_args(["status"])) == 0


def test_global_options_work_on_either_side_of_the_subcommand(monkeypatch, tmp_path):
    """``--yes latch`` and ``latch --yes`` must mean the same thing."""
    _cluster_env(monkeypatch, tmp_path)
    before = _command_args(["--yes", "--mode", "paper", "latch", "--reason", "x"])
    after = _command_args(["latch", "--yes", "--mode", "paper", "--reason", "x"])
    assert (before.yes, before.mode) == (after.yes, after.mode) == (True, "paper")
    assert getattr(_command_args(["status"]), "yes", False) is False
