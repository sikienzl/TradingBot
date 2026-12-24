"""Profile-selected shared safety store: kill switch, risk state and reservations.

Audit point 4 requires that the hard risk guardrails and the kill switch are
evaluated immediately before every order and can always veto it. Audit point 6
requires more than a local file lock to coordinate several nodes for one
account. On the single-Pi and x86-64 profiles the durable state is the existing
host-local file pair; on the CM5 cluster the same state lives in the PostgreSQL
schema that already carries the execution lease and the safety order journal.

This module owns that choice and the rules around it:

* the backend is selected once, from :mod:`src.shared_safety_config`, and never
  falls back in either direction;
* a snapshot is only usable when it is present, readable, fresh and has no
  unresolved order reservation;
* every mutation is a compare-and-swap, retried a bounded number of times, and
  running out of retries blocks the order instead of guessing;
* authorising an order reserves it in the store *before* submission, so a crash
  or a lost confirmation leaves a visible blocker rather than a free BUY slot.

``psycopg`` is never imported at module scope: the Pi profile must be able to
import this module without a database driver installed.
"""
from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from typing import Any, Protocol

from src.kill_switch import activate_kill_switch, kill_switch_active
from src.risk_guardrails import (
    BUY_BUDGET_WINDOW,
    GuardrailState,
    can_open_new_positions,
)
from src.risk_state import (
    RiskState,
    apply_risk_snapshot,
    parse_risk_state_payload,
    read_risk_state,
    risk_state_revision_for_path,
    risk_state_to_payload,
    write_risk_state_cas,
)
from src.shared_safety_config import (
    SharedSafetySettings,
    load_shared_safety_settings,
)

logger = logging.getLogger(__name__)

#: Actions the coordinator authorises. Only BUY consumes the hourly budget.
BUY_ACTION = "buy"
SELL_ACTION = "sell"
_AUTHORIZED_ACTIONS = frozenset({BUY_ACTION, SELL_ACTION})


class SafetyStoreError(RuntimeError):
    """The shared safety state cannot be trusted; new orders must be blocked."""


class SafetyStoreUnavailable(SafetyStoreError):
    """The store itself could not be reached or queried."""


class SafetyStoreConflict(SafetyStoreError):
    """Another writer changed the state first and the retry limit is reached."""


class SafetyStateStale(SafetyStoreError):
    """The stored state exists but is too old to authorise an order."""


class SafetyStateMissing(SafetyStoreError):
    """The scope has no stored state at all.

    A separate type because the operator action differs: an absent row is seeded
    with the management command, while an unreadable row has to be repaired. The
    preflight still blocks both, so this only sharpens the reporting.
    """


@dataclass(frozen=True)
class SafetyStoreSnapshot:
    """One authoritative risk snapshot plus the store metadata around it."""

    state: RiskState
    revision: int
    updated_utc: datetime | None
    pending_client_order_id: str | None
    unreadable: bool = False
    stale: bool = False


@dataclass(frozen=True)
class KillSwitchSnapshot:
    """The effective kill switch for this profile, plus how well it is known."""

    active: bool
    reason: str
    updated_utc: datetime | None
    readable: bool


@dataclass(frozen=True)
class OrderPreflight:
    """The store's answer to "may this order be submitted right now?".

    ``reservation_id`` is set only when the store committed a reservation, so a
    caller can never treat a denial as a reservation to release.
    """

    allowed: bool
    reason: str
    revision: int
    reservation_id: str | None
    snapshot: SafetyStoreSnapshot


@dataclass(frozen=True)
class SharedSafetyStatus:
    """Operational view used by the health marker and the readiness checks."""

    enabled: int
    store_up: int
    status_present: int
    state_present: int
    state_fresh: int
    kill_switch_active: int
    pending_order: int
    checked_at: datetime
    reason: str


class SharedSafetyBackend(Protocol):
    """Durable safety state for one account/mode/venue scope."""

    def read_risk(self) -> SafetyStoreSnapshot: ...

    def write_risk(
        self,
        state: RiskState,
        expected_revision: int,
        *,
        pending_client_order_id: str | None,
        now_utc: datetime,
    ) -> SafetyStoreSnapshot: ...

    def read_kill_switch(self) -> KillSwitchSnapshot: ...

    def activate_kill_switch(self, reason: str, *, now_utc: datetime) -> None: ...


def _snapshot_from_state(
    state: RiskState, revision: int, *, unreadable: bool = False
) -> SafetyStoreSnapshot:
    return SafetyStoreSnapshot(
        state=state,
        revision=revision,
        updated_utc=state.updated_utc,
        pending_client_order_id=state.pending_client_order_id,
        unreadable=unreadable,
    )


def _dry_run_from(source: Mapping[str, str]) -> bool:
    """DRY_RUN is the process mode; anything but an explicit opt-out is dry."""
    raw = str(source.get("DRY_RUN", "true")).strip().lower()
    return raw not in ("0", "false", "no", "off")


def snapshot_age_seconds(
    snapshot: SafetyStoreSnapshot, now_utc: datetime | None = None
) -> float | None:
    """Age of the snapshot per the store's own timestamp, ``None`` if unknown.

    Freshness is judged from the timestamp the store declared for the row or
    file it just read, not from a field of the decoded document, so a backend
    that keeps its own ``updated_utc`` column is honoured the same way.
    """
    if snapshot.updated_utc is None:
        return None
    now = now_utc or datetime.now(UTC)
    return (now - snapshot.updated_utc.astimezone(UTC)).total_seconds()


class LocalFileSafetyBackend:
    """Host-local files: the Pi and x86-64 profile, unchanged in behaviour.

    The revision token is the file's modification time, which makes the local
    path a compare-and-swap as well: two processes on one host can no longer
    both append to the same hourly BUY budget.
    """

    def __init__(self, settings: SharedSafetySettings) -> None:
        self._settings = settings
        self._risk_file = settings.risk_state_file
        # kill_switch.py reads the path from a config-like object.
        self._kill_switch_config = _KillSwitchTarget(settings.kill_switch_file)

    def read_risk(self) -> SafetyStoreSnapshot:
        state = read_risk_state(self._risk_file, logger=logger)
        revision = risk_state_revision_for_path(self._risk_file)
        return _snapshot_from_state(state, revision, unreadable=state.unreadable)

    def write_risk(
        self,
        state: RiskState,
        expected_revision: int,
        *,
        pending_client_order_id: str | None,
        now_utc: datetime,
    ) -> SafetyStoreSnapshot:
        candidate = replace(state, pending_client_order_id=pending_client_order_id)
        if not self._risk_file:
            # Persistence is opt-in: an empty path means the operator disabled
            # it, which is a no-op and never a store outage.
            return _snapshot_from_state(candidate, 0)
        if not write_risk_state_cas(
            candidate, self._risk_file, expected_revision,
            now_utc=now_utc, logger=logger,
        ):
            raise SafetyStoreConflict("Local risk state changed concurrently")
        written = read_risk_state(self._risk_file, logger=logger)
        if written.unreadable:
            raise SafetyStoreUnavailable("Local risk state is unreadable after writing")
        return _snapshot_from_state(
            written, risk_state_revision_for_path(self._risk_file))

    def read_kill_switch(self) -> KillSwitchSnapshot:
        active = kill_switch_active(self._kill_switch_config)
        return KillSwitchSnapshot(
            active=active,
            reason=_local_kill_switch_reason(self._settings.kill_switch_file) if active else "",
            updated_utc=None,
            readable=True,
        )

    def activate_kill_switch(self, reason: str, *, now_utc: datetime) -> None:
        activate_kill_switch(self._kill_switch_config, reason, logger)


class _KillSwitchTarget:
    """Minimal config stand-in so ``kill_switch.py`` stays the only writer."""

    def __init__(self, path: str) -> None:
        self.kill_switch_file = path


def _local_kill_switch_reason(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.readline().strip()
    except OSError:
        return "kill switch marker present"


class PostgresSafetyBackend:
    """Cluster backend: the safety schema of the lease database.

    ``src.trading_safety_store`` is imported lazily because it imports
    ``psycopg`` at module scope, and the Pi profile has no such package. A
    missing driver is a store outage, never a reason to use local files.
    """

    def __init__(self, settings: SharedSafetySettings) -> None:
        self._settings = settings
        try:
            from src import trading_safety_store as store_module
        except ImportError as exc:  # pragma: no cover - depends on the profile
            raise SafetyStoreUnavailable(
                "Shared safety is enabled but the PostgreSQL driver is not "
                "installed; new orders stay blocked"
            ) from exc
        self._module = store_module
        self._scope = store_module.Scope(
            settings.account_id, store_module.Mode(settings.mode), settings.venue)
        self._store = store_module.TradingSafetyStore(self._connect)

    def _connect(self) -> Any:
        import psycopg

        return psycopg.connect(
            self._settings.database_url,
            connect_timeout=max(1, int(self._settings.connect_timeout_seconds)),
            options=f"-c search_path={self._settings.schema}",
        )

    def read_risk(self) -> SafetyStoreSnapshot:
        try:
            record = self._store.load_risk(self._scope)
        except self._module.NotFound as exc:
            raise SafetyStateMissing(
                "Shared risk state row is missing; seed it with "
                "scripts/manage_shared_safety_store.py"
            ) from exc
        except self._module.DatabaseError as exc:
            raise SafetyStoreUnavailable(str(exc)) from exc
        try:
            state, updated = parse_risk_state_payload(record.state)
        except (TypeError, ValueError) as exc:
            raise SafetyStoreError(f"Shared risk state is invalid: {exc}") from exc
        state.revision = record.version
        # A row that exists is persisted state: the same flag the file backend
        # gets from ``read_risk_state``, so the startup log stays accurate.
        state.restored = True
        return SafetyStoreSnapshot(
            state=state,
            revision=record.version,
            updated_utc=updated,
            pending_client_order_id=state.pending_client_order_id,
        )

    def write_risk(
        self,
        state: RiskState,
        expected_revision: int,
        *,
        pending_client_order_id: str | None,
        now_utc: datetime,
    ) -> SafetyStoreSnapshot:
        candidate = replace(state, pending_client_order_id=pending_client_order_id)
        payload = risk_state_to_payload(candidate, now_utc=now_utc)
        try:
            record = self._store.save_risk(
                self._scope, payload, max(0, int(expected_revision)))
        except self._module.Conflict as exc:
            raise SafetyStoreConflict(str(exc)) from exc
        except self._module.DatabaseError as exc:
            raise SafetyStoreUnavailable(str(exc)) from exc
        written, updated = parse_risk_state_payload(record.state)
        written.revision = record.version
        return SafetyStoreSnapshot(
            state=written,
            revision=record.version,
            updated_utc=updated,
            pending_client_order_id=written.pending_client_order_id,
        )

    def read_kill_switch(self) -> KillSwitchSnapshot:
        try:
            record = self._store.load_kill_switch(self._scope)
        except self._module.NotFound:
            # Never written means no operator ever latched this scope.
            return KillSwitchSnapshot(False, "", None, True)
        except self._module.DatabaseError as exc:
            raise SafetyStoreUnavailable(str(exc)) from exc
        return KillSwitchSnapshot(
            record.active, record.reason, record.updated_utc, True)

    def activate_kill_switch(self, reason: str, *, now_utc: datetime) -> None:
        try:
            self._store.activate_kill_switch(self._scope, reason, updated_utc=now_utc)
        except (self._module.DatabaseError, ValueError) as exc:
            raise SafetyStoreUnavailable(
                f"Shared kill switch could not be latched: {exc}"
            ) from exc

    def clear_kill_switch(self, reason: str, *, now_utc: datetime) -> KillSwitchSnapshot:
        """Release the shared latch.

        Operator-only on purpose: nothing in the runtime path may clear a
        cluster switch, because a process that hit its own risk limit must not
        be able to re-arm every node by deleting the reason it was stopped. The
        reason of the release is stored, so the audit trail stays readable.
        """
        try:
            record = self._store.clear_kill_switch(
                self._scope, reason, updated_utc=now_utc)
        except (self._module.DatabaseError, ValueError) as exc:
            raise SafetyStoreUnavailable(
                f"Shared kill switch could not be cleared: {exc}"
            ) from exc
        return KillSwitchSnapshot(record.active, record.reason, record.updated_utc, True)

    def initialize_schema(self) -> None:
        """Create the safety tables when absent.

        Explicit and operator-run: the bot never creates the shared schema, so a
        missing table stays a blocking finding instead of being papered over by
        a runtime that silently builds an empty risk state for one scope.
        """
        try:
            self._store.initialize()
        except self._module.DatabaseError as exc:
            raise SafetyStoreUnavailable(
                f"Safety schema could not be initialised: {exc}"
            ) from exc

    def schema_missing_tables(self) -> list[str]:
        """Safety tables the connected schema does not have, ``[]`` when ready."""
        try:
            return list(self._store.missing_tables())
        except self._module.DatabaseError as exc:
            raise SafetyStoreUnavailable(str(exc)) from exc


class SharedSafetyCoordinator:
    """Single entry point for safety state on any profile."""

    def __init__(
        self,
        backend: SharedSafetyBackend,
        settings: SharedSafetySettings,
        *,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self._backend = backend
        self._settings = settings
        self._enforce_freshness = settings.enabled
        self._dry_run = _dry_run_from(os.environ if environ is None else environ)

    @property
    def settings(self) -> SharedSafetySettings:
        return self._settings

    @property
    def enabled(self) -> bool:
        return self._settings.enabled

    def restore(self, *, now_utc: datetime | None = None) -> SafetyStoreSnapshot:
        """Load the authoritative snapshot, refusing an untrustworthy one.

        Live mode must not start against missing, corrupt or stale state: the
        daily-loss anchor and the hourly BUY budget would be unknown, and a
        process that trades against unknown guardrails is exactly what audit
        point 4 forbids. Dry-run may continue, because it places no orders.
        """
        snapshot = self._backend.read_risk()
        if snapshot.unreadable:
            raise SafetyStoreError("Shared risk state is unreadable")
        snapshot = self._apply_staleness(snapshot, now_utc=now_utc)
        if snapshot.stale and not self._dry_run:
            raise SafetyStateStale(
                f"Shared risk state is older than "
                f"{self._settings.max_state_age_seconds}s"
            )
        return snapshot

    def refresh(
        self,
        *,
        require_fresh: bool = True,
        now_utc: datetime | None = None,
    ) -> SafetyStoreSnapshot:
        snapshot = self._backend.read_risk()
        if snapshot.unreadable:
            raise SafetyStoreError("Shared risk state is unreadable")
        if require_fresh:
            snapshot = self._apply_staleness(snapshot, now_utc=now_utc)
            if snapshot.stale:
                raise SafetyStateStale(
                    f"Shared risk state is older than "
                    f"{self._settings.max_state_age_seconds}s"
                )
        return snapshot

    def read_snapshot(
        self,
        *,
        require_fresh: bool = True,
        now_utc: datetime | None = None,
    ) -> SafetyStoreSnapshot:
        """The stored snapshot with staleness applied, without content checks.

        :meth:`refresh` is the authorising read and refuses an untrustworthy
        snapshot, which is the right answer for an order but a useless one for
        monitoring: the readiness report and the health marker have to say *why*
        the state is unusable, so they read the snapshot itself and report
        ``unreadable`` instead of only seeing an exception.
        """
        snapshot = self._backend.read_risk()
        if require_fresh:
            snapshot = self._apply_staleness(snapshot, now_utc=now_utc)
        return snapshot

    def update(
        self,
        mutation: Callable[[RiskState], RiskState],
        *,
        pending_client_order_id: str | None = None,
        now_utc: datetime | None = None,
    ) -> SafetyStoreSnapshot:
        """Apply ``mutation`` under compare-and-swap with a bounded retry."""
        now = now_utc or datetime.now(UTC)
        last_conflict: SafetyStoreConflict | None = None
        for _attempt in range(self._settings.cas_retries + 1):
            snapshot = self._backend.read_risk()
            if snapshot.unreadable:
                raise SafetyStoreError("Shared risk state is unreadable")
            candidate = mutation(snapshot.state)
            try:
                return self._backend.write_risk(
                    candidate, snapshot.revision,
                    pending_client_order_id=pending_client_order_id,
                    now_utc=now,
                )
            except SafetyStoreConflict as exc:
                last_conflict = exc
        raise SafetyStoreConflict(
            f"Risk state changed {self._settings.cas_retries + 1} times in a row; "
            "new orders stay blocked"
        ) from last_conflict

    # --- bot-facing bookkeeping -------------------------------------------------
    #
    # ``src.trading_bot`` keeps its risk counters in a :class:`RiskMirror` and
    # reaches the store only through the methods below, so there is one place
    # left where a counter changes and one place where the store is written.

    def _mutation_base(self, state: RiskState, mirror: RiskMirror) -> RiskState:
        """What a mirror-driven mutation starts from.

        On the host-local profile the file is a projection of the mirror, so the
        counters come from the mirror and the compare-and-swap token still
        detects a second process on the same host. In shared mode the row is the
        authority: seeding from the mirror would silently overwrite what another
        node changed since the last read.
        """
        if self._settings.enabled:
            return state
        return apply_risk_snapshot(state, mirror.to_state())

    def load_into_mirror(
        self, mirror: RiskMirror, *, now_utc: datetime | None = None
    ) -> SafetyStoreSnapshot:
        """Restore the store into ``mirror``, refusing untrustworthy state."""
        snapshot = self.restore(now_utc=now_utc)
        mirror.apply(snapshot.state)
        return snapshot

    def persist_mirror(self, mirror: RiskMirror) -> SafetyStoreSnapshot:
        """Write the mirror's counters back under compare-and-swap.

        The mirror is re-synced from the row that was written, because in shared
        mode the write may have kept counters the mirror never had.
        """
        snapshot = self.update(lambda state: self._mutation_base(state, mirror))
        mirror.apply(snapshot.state)
        return snapshot

    def record_close_result(
        self,
        mirror: RiskMirror,
        *,
        consecutive_losses: int,
        buy_pause_until_utc: datetime | None,
    ) -> SafetyStoreSnapshot:
        """Persist the loss streak a confirmed close produced.

        Only the two counters a close result owns are written. The daily anchor
        and the hourly BUY budget keep whatever the store says they are, so a
        close on one node cannot roll back another node's budget.
        """
        def mutate(state: RiskState) -> RiskState:
            return replace(
                self._mutation_base(state, mirror),
                consecutive_losses=max(0, int(consecutive_losses)),
                buy_pause_until_utc=buy_pause_until_utc,
            )

        snapshot = self.update(mutate)
        mirror.apply(snapshot.state)
        return snapshot

    def set_daily_anchor(
        self,
        mirror: RiskMirror,
        portfolio_value: float,
        *,
        now_utc: datetime | None = None,
    ) -> bool:
        """Claim the daily risk anchor for the current UTC day.

        The anchor is the daily-loss budget, so two processes must not each
        claim their own portfolio value: the first write wins and every later
        one reloads the winner instead of overwriting it. Returns True only for
        the process that actually set it.
        """
        now = now_utc or datetime.now(UTC)
        today = now.date()
        claimed = False

        def mutate(state: RiskState) -> RiskState:
            nonlocal claimed
            base = self._mutation_base(state, mirror)
            if base.anchor_date == today:
                return base
            claimed = True
            return replace(
                base, anchor_date=today, anchor_value=float(portfolio_value),
                consecutive_losses=0, buy_pause_until_utc=None,
            )

        snapshot = self.update(mutate, now_utc=now)
        mirror.apply(snapshot.state)
        return claimed

    def register_buy(
        self, mirror: RiskMirror, *, now_utc: datetime | None = None
    ) -> SafetyStoreSnapshot:
        """Add one BUY to the hourly budget and persist it.

        A shared preflight already consumed one slot when it reserved the order,
        so a confirmed fill must not charge the budget twice: the pending
        reservation of the same scope is what tells the two cases apart. Without
        a reservation (dry-run, or an order with no idempotency key) the slot is
        charged here, exactly as before the store existed.
        """
        now = now_utc or datetime.now(UTC)
        if self._settings.enabled and mirror.pending_client_order_id:
            # Nothing to charge: the row already carries this order's slot.
            snapshot = self.refresh(require_fresh=False, now_utc=now)
            mirror.apply(snapshot.state)
            return snapshot

        def mutate(state: RiskState) -> RiskState:
            base = self._mutation_base(state, mirror)
            timestamps = list(base.buy_timestamps_utc or [])
            timestamps.append(now)
            cutoff = now - BUY_BUDGET_WINDOW
            return replace(
                base, buy_timestamps_utc=[ts for ts in timestamps if ts >= cutoff])

        snapshot = self.update(mutate, now_utc=now)
        mirror.apply(snapshot.state)
        return snapshot

    def register_sell(
        self,
        mirror: RiskMirror,
        coin: str,
        *,
        now_utc: datetime | None = None,
    ) -> SafetyStoreSnapshot:
        """Record the last SELL of ``coin`` for the re-entry cooldown."""
        now = now_utc or datetime.now(UTC)

        def mutate(state: RiskState) -> RiskState:
            base = self._mutation_base(state, mirror)
            last_sell = dict(base.last_sell_timestamps_utc or {})
            last_sell[str(coin).upper()] = now
            return replace(base, last_sell_timestamps_utc=last_sell)

        snapshot = self.update(mutate, now_utc=now)
        mirror.apply(snapshot.state)
        return snapshot

    def preflight_order(
        self,
        *,
        config: Any,
        action: str,
        coin: str,
        client_order_id: str,
        portfolio_value: float | None,
        now_utc: datetime | None = None,
    ) -> OrderPreflight:
        """Last authorisation before ``submit_market_order``.

        The order of the checks is deliberate and is the fail-closed contract:
        the switch first, then the state itself, then the entry guardrails. A
        denial never reserves anything; an allowance is only returned after the
        reservation committed.
        """
        now = now_utc or datetime.now(UTC)
        action_key = str(action or "").strip().lower()
        if action_key not in _AUTHORIZED_ACTIONS:
            return self._denied(f"Unknown order action {action!r}", None)
        if not str(client_order_id or "").strip():
            return self._denied("Order requires a client order id", None)
        switch = self.kill_switch_snapshot()
        if switch.active or not switch.readable:
            return self._denied(
                f"Kill switch active ({switch.reason or 'reason unknown'})", None)
        try:
            snapshot = self.refresh(require_fresh=True, now_utc=now)
        except SafetyStoreError as exc:
            return self._denied(str(exc), None)
        if snapshot.pending_client_order_id:
            return self._denied(
                f"Unresolved order reservation {snapshot.pending_client_order_id}",
                snapshot,
            )
        allowed, reason = self._evaluate_entry(
            config, snapshot, action_key, portfolio_value, now)
        if not allowed:
            return self._denied(reason, snapshot)
        return self._reserve(
            snapshot, action_key, client_order_id, config, now)

    def _evaluate_entry(
        self,
        config: Any,
        snapshot: SafetyStoreSnapshot,
        action_key: str,
        portfolio_value: float | None,
        now: datetime,
    ) -> tuple[bool, str]:
        """Entry guardrails only; SELL is never gated by the BUY budget."""
        if action_key != BUY_ACTION:
            return True, ""
        if portfolio_value is None:
            return False, "Portfolio value unknown - daily-loss budget unknown"
        guardrail = GuardrailState(
            buy_pause_until_utc=snapshot.state.buy_pause_until_utc,
            daily_anchor_value=snapshot.state.anchor_value,
            buy_timestamps_utc=list(snapshot.state.buy_timestamps_utc or []),
            risk_state_unreadable=snapshot.unreadable,
        )
        return can_open_new_positions(
            config, guardrail, float(portfolio_value), now_utc=now)

    def _reserve(
        self,
        snapshot: SafetyStoreSnapshot,
        action_key: str,
        client_order_id: str,
        config: Any,
        now: datetime,
    ) -> OrderPreflight:
        def mutate(state: RiskState) -> RiskState:
            if action_key != BUY_ACTION:
                return state
            timestamps = list(state.buy_timestamps_utc or [])
            timestamps.append(now)
            return replace(state, buy_timestamps_utc=timestamps)

        try:
            reserved = self.update(
                mutate, pending_client_order_id=client_order_id, now_utc=now)
        except SafetyStoreError as exc:
            return self._denied(str(exc), snapshot)
        return OrderPreflight(
            allowed=True,
            reason="reserved",
            revision=reserved.revision,
            reservation_id=client_order_id,
            snapshot=reserved,
        )

    def _denied(
        self, reason: str, snapshot: SafetyStoreSnapshot | None
    ) -> OrderPreflight:
        logger.warning("Shared safety preflight denied the order: %s", reason)
        return OrderPreflight(
            allowed=False,
            reason=reason,
            revision=int(snapshot.revision) if snapshot else 0,
            reservation_id=None,
            snapshot=snapshot or SafetyStoreSnapshot(
                state=RiskState(unreadable=True), revision=0, updated_utc=None,
                pending_client_order_id=None, unreadable=True),
        )

    def complete_order(
        self,
        client_order_id: str,
        *,
        state: RiskState,
        now_utc: datetime | None = None,
    ) -> SafetyStoreSnapshot:
        """Commit the confirmed risk state and release the matching reservation."""
        expected = str(client_order_id or "")

        def mutate(current: RiskState) -> RiskState:
            if current.pending_client_order_id not in (None, expected):
                raise SafetyStoreConflict(
                    f"Reservation {current.pending_client_order_id} does not match "
                    f"{expected}"
                )
            return apply_risk_snapshot(RiskState(), state)

        return self.update(mutate, pending_client_order_id=None,
                           now_utc=now_utc or datetime.now(UTC))

    def abort_known_rejection(
        self,
        client_order_id: str,
        *,
        now_utc: datetime | None = None,
    ) -> SafetyStoreSnapshot:
        """Release a reservation only for a confirmed terminal rejection."""
        expected = str(client_order_id or "")

        def mutate(current: RiskState) -> RiskState:
            if current.pending_client_order_id != expected:
                raise SafetyStoreConflict(
                    f"Reservation {current.pending_client_order_id} does not match "
                    f"{expected}"
                )
            return current

        return self.update(mutate, pending_client_order_id=None,
                           now_utc=now_utc or datetime.now(UTC))

    def seed(
        self, state: RiskState, *, now_utc: datetime | None = None
    ) -> SafetyStoreSnapshot:
        """Create the shared risk row of a scope that has none. Never replaces one.

        Audit point 4 makes the row the authority, so the first deployment has
        to start from a real, reconciled history rather than a neutral reset that
        would erase the daily-loss anchor and the hourly BUY budget. The
        compare-and-swap token is 0, which means "insert", and an existing row
        comes back as a conflict instead of an overwrite: two operators seeding
        at once cannot both win, and a seed can never roll back live counters.
        """
        if not self._settings.enabled:
            raise SafetyStoreError(
                "Seeding writes the shared row; the host-local backend keeps "
                "its own risk-state file"
            )
        try:
            self._backend.read_risk()
        except SafetyStateMissing:
            pass
        else:
            raise SafetyStoreConflict(
                "Shared risk state already exists; seeding never replaces it"
            )
        return self._backend.write_risk(
            state, 0, pending_client_order_id=state.pending_client_order_id,
            now_utc=now_utc or datetime.now(UTC),
        )

    def initialize_schema(self) -> None:
        """Create the durable safety tables. Operator-run, never called at runtime."""
        create = getattr(self._backend, "initialize_schema", None)
        if create is None:
            raise SafetyStoreError(
                "This backend has no schema to create: the host-local profile "
                "stores its state in files"
            )
        create()

    def clear_kill_switch(
        self, reason: str, *, now_utc: datetime | None = None
    ) -> KillSwitchSnapshot:
        """Release a shared latch. Operator-only, and never available locally.

        The runtime path can only latch a switch, never clear one: a process
        that was stopped by its own risk limit must not be able to re-arm every
        node. On the host-local profile the marker is a file the operator
        removes by hand, and inventing a second deletion path here would not
        make that safer.
        """
        clear = getattr(self._backend, "clear_kill_switch", None)
        if clear is None:
            raise SafetyStoreError(
                "The host-local kill switch is the marker file "
                f"{self._settings.kill_switch_file}; remove it to clear it"
            )
        return clear(str(reason or "unspecified"),
                     now_utc=now_utc or datetime.now(UTC))

    def kill_switch_active(self) -> bool:
        """True when the switch is latched *or* its state cannot be established."""
        return self.kill_switch_snapshot().active

    def kill_switch_snapshot(self) -> KillSwitchSnapshot:
        """The effective switch, with ``readable`` False when the store failed.

        Public because the readiness report has to distinguish "the switch is
        clear" from "the switch could not be read", which the preflight treats
        identically but an operator must not.
        """
        try:
            return self._backend.read_kill_switch()
        except SafetyStoreError as exc:
            logger.critical(
                "Kill switch state is unknown (%s); treating it as active.", exc)
            return KillSwitchSnapshot(True, f"kill switch state unknown: {exc}",
                                       None, False)

    def activate_kill_switch(
        self,
        reason: str,
        *,
        now_utc: datetime | None = None,
    ) -> None:
        self._backend.activate_kill_switch(
            str(reason or "unspecified"), now_utc=now_utc or datetime.now(UTC))

    def store_reachable(self) -> tuple[bool, str]:
        """Whether the store answers a read at all, without trusting the content.

        The readiness report needs the reachability of the store separated from
        the state of the row: "the safety schema is not there" and "the risk row
        is stale" are different operator actions, and a preflight that only ever
        reports a blocked order hides that difference. Never raises.
        """
        if not self._settings.enabled:
            return True, "shared safety disabled"
        try:
            self._backend.read_kill_switch()
        except SafetyStoreError as exc:
            return False, str(exc)
        return True, "shared store reachable"

    def schema_ready(self) -> tuple[bool, str]:
        """Whether the durable tables behind the store exist. Never raises.

        Only a backend with a schema answers; the host-local file backend has
        nothing to create and is reported as ready.
        """
        probe = getattr(self._backend, "schema_missing_tables", None)
        if probe is None:
            return True, "backend needs no schema"
        try:
            missing = list(probe())
        except SafetyStoreError as exc:
            return False, str(exc)
        if missing:
            return False, "missing table(s): " + ", ".join(missing)
        return True, "safety schema present"

    def status(self, *, now_utc: datetime | None = None) -> SharedSafetyStatus:
        """Best-effort operational snapshot; never raises."""
        now = now_utc or datetime.now(UTC)
        if not self._settings.enabled:
            return SharedSafetyStatus(
                enabled=0, store_up=0, status_present=0, state_present=0,
                state_fresh=0, kill_switch_active=int(self.kill_switch_active()),
                pending_order=0, checked_at=now, reason="shared safety disabled")
        switch = self.kill_switch_snapshot()
        try:
            snapshot = self.read_snapshot(now_utc=now)
        except SafetyStateMissing as exc:
            # The store answered, only the scope has no row yet: the store is up
            # and the operator has to seed it, which is a different finding from
            # an outage and must not look like one in monitoring.
            return SharedSafetyStatus(
                enabled=1, store_up=1, status_present=1, state_present=0,
                state_fresh=0, kill_switch_active=int(switch.active),
                pending_order=0, checked_at=now, reason=str(exc))
        except SafetyStoreError as exc:
            return SharedSafetyStatus(
                enabled=1, store_up=0, status_present=1, state_present=0,
                state_fresh=0, kill_switch_active=int(switch.active),
                pending_order=0, checked_at=now, reason=str(exc))
        reason = _status_reason(snapshot, switch)
        return SharedSafetyStatus(
            enabled=1, store_up=1, status_present=1,
            state_present=int(not snapshot.unreadable),
            state_fresh=int(not snapshot.unreadable and not snapshot.stale),
            kill_switch_active=int(switch.active),
            pending_order=int(snapshot.pending_client_order_id is not None),
            checked_at=now,
            reason=reason,
        )

    def _apply_staleness(
        self, snapshot: SafetyStoreSnapshot, *, now_utc: datetime | None = None
    ) -> SafetyStoreSnapshot:
        """Mark a snapshot stale. Only meaningful for the shared backend."""
        if not self._enforce_freshness:
            return snapshot
        age = snapshot_age_seconds(snapshot, now_utc=now_utc)
        stale = age is None or age > self._settings.max_state_age_seconds
        if stale:
            return replace(snapshot, stale=True)
        return snapshot


class RiskMirror:
    """The bot's risk counters, held once and mirrored from the store.

    ``src.trading_bot`` exposes these counters as attributes for existing
    consumers (the AI-copilot snapshot, the re-entry cooldown and the entry
    guardrails). Keeping them in one object instead of six bot attributes means
    there is exactly one way for them to change: a store snapshot, or a mutation
    that is written back through :meth:`SharedSafetyCoordinator.update`. In
    shared mode the store is the authority and the mirror is only ever a view of
    the snapshot it just read or wrote.
    """

    def __init__(self) -> None:
        self.anchor_date: date | None = None
        self.anchor_value: float = 0.0
        self.consecutive_losses: int = 0
        self.buy_pause_until_utc: datetime | None = None
        self.buy_timestamps_utc: list[datetime] = []
        self.last_sell_timestamps_utc: dict[str, datetime] = {}
        #: True when the durable risk state exists but cannot be trusted.
        self.unreadable: bool = False
        #: True when a snapshot was loaded from the store instead of starting neutral.
        self.restored: bool = False
        #: Client order id of an authorised order the store has not resolved yet.
        self.pending_client_order_id: str | None = None

    @classmethod
    def from_state(cls, state: RiskState) -> RiskMirror:
        mirror = cls()
        mirror.apply(state)
        return mirror

    def apply(self, state: RiskState) -> None:
        """Replaces every counter with ``state``; never a partial update."""
        self.anchor_date = state.anchor_date
        self.anchor_value = state.anchor_value
        self.consecutive_losses = state.consecutive_losses
        self.buy_pause_until_utc = state.buy_pause_until_utc
        self.buy_timestamps_utc = list(state.buy_timestamps_utc or [])
        self.last_sell_timestamps_utc = dict(state.last_sell_timestamps_utc or {})
        self.unreadable = state.unreadable
        self.restored = state.restored
        self.pending_client_order_id = state.pending_client_order_id

    def to_state(self) -> RiskState:
        """The mirror as a store snapshot, for a compare-and-swap write."""
        return RiskState(
            anchor_date=self.anchor_date,
            anchor_value=self.anchor_value,
            consecutive_losses=self.consecutive_losses,
            buy_pause_until_utc=self.buy_pause_until_utc,
            buy_timestamps_utc=list(self.buy_timestamps_utc),
            last_sell_timestamps_utc=dict(self.last_sell_timestamps_utc),
            pending_client_order_id=self.pending_client_order_id,
        )

    def guardrail_state(self) -> GuardrailState:
        """The counters in the shape :func:`can_open_new_positions` evaluates."""
        return GuardrailState(
            buy_pause_until_utc=self.buy_pause_until_utc,
            daily_anchor_value=self.anchor_value,
            buy_timestamps_utc=self.buy_timestamps_utc,
            risk_state_unreadable=self.unreadable,
        )


def _status_reason(
    snapshot: SafetyStoreSnapshot, switch: KillSwitchSnapshot
) -> str:
    """First unusable condition, in the same order the preflight applies them."""
    if switch.active:
        return f"kill switch active: {switch.reason or 'reason unknown'}"
    if snapshot.unreadable:
        return "risk state unreadable"
    if snapshot.stale:
        return "risk state stale"
    if snapshot.pending_client_order_id:
        return f"unresolved reservation {snapshot.pending_client_order_id}"
    return "ok"


def build_shared_safety_coordinator(
    config: Any,
    *,
    dry_run: bool | None = None,
    environ: Mapping[str, str] | None = None,
) -> SharedSafetyCoordinator:
    """Select the backend once, from configuration. No fallback, ever."""
    settings = load_shared_safety_settings(config, dry_run=dry_run, environ=environ)
    backend: SharedSafetyBackend = (
        PostgresSafetyBackend(settings) if settings.enabled
        else LocalFileSafetyBackend(settings)
    )
    logger.info(
        "Shared safety store: %s (mode=%s, account=%s, venue=%s)",
        "postgresql" if settings.enabled else "local files",
        settings.mode, settings.account_id or "-", settings.venue,
    )
    return SharedSafetyCoordinator(backend, settings, environ=environ)
