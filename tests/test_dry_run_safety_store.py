"""Unit tests for the dry-run snapshot store.

These tests drive ``DryRunStore`` against a fake PostgreSQL session, so they
assert the SQL the store emits, the parameter binding, the transaction/rollback
event sequence and the error mapping. The real Postgres integration contract is
documented in ``docs/trading_safety_store.md``; the store is intentionally not
wired into the trading bot.
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Self

import psycopg
import pytest

from src.dry_run_safety_store import (
    DryRunStore,
    RecoveryConflict,
    RecoveryStoreError,
    Snapshot,
)


class FakeCursor:
    def __init__(self, server: FakeServer) -> None:
        self._server = server

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def execute(self, query: str, params: object = None) -> None:
        self._server.calls.append((query, params))
        if self._server.fail_at == len(self._server.calls):
            raise self._server.query_error

    def fetchone(self) -> object:
        return self._server.result


class FakeSession:
    autocommit = False
    info = SimpleNamespace(transaction_status=psycopg.pq.TransactionStatus.IDLE)

    def __init__(self, server: FakeServer) -> None:
        self._server = server

    @contextmanager
    def transaction(self):
        self._server.events.append("begin")
        try:
            yield
            if self._server.commit_error:
                raise psycopg.OperationalError("commit failed")
        except BaseException:
            self._server.events.append("rollback")
            raise
        else:
            self._server.events.append("commit")

    def cursor(self, **kwargs: object) -> FakeCursor:
        assert kwargs.get("row_factory") is not None
        return FakeCursor(self._server)

    def close(self) -> None:
        self._server.events.append("close")


class FakeServer:
    """Stands in for the parts of PostgreSQL the store touches."""

    def __init__(self, *, lock_held: bool = False) -> None:
        self.lock_held = lock_held
        self.events: list[str] = []
        self.calls: list[tuple[str, object]] = []
        self.fail_at: int | None = None
        self.query_error: BaseException = psycopg.OperationalError("query failed")
        self.commit_error = False
        self.close_error: BaseException | None = None
        # Value returned by the next fetchone(); the ownership query reports the
        # lock state, so the default depends on lock_held.
        self.result: object = (not lock_held,)

    def session(self) -> FakeSession:
        session = FakeSession(self)
        if self.close_error is not None:
            session.close = self._fail_close  # type: ignore[method-assign]
        return session

    def _fail_close(self) -> None:
        self.events.append("close")
        raise self.close_error


def make_store(server: FakeServer, scope: str = "dry-run-a") -> DryRunStore:
    return DryRunStore(server.session, scope)


def lock_key(server: FakeServer) -> int:
    query, params = server.calls[0]
    assert "pg_try_advisory_lock(%s)" in query
    assert isinstance(params, tuple) and len(params) == 1
    return int(params[0])


# ---------------------------------------------------------------------------
# Ownership
# ---------------------------------------------------------------------------


def test_ownership_lock_is_taken_before_any_work() -> None:
    server = FakeServer()
    store = make_store(server)
    assert server.events == ["begin", "commit"]
    query = server.calls[0][0]
    assert "pg_try_advisory_lock" in query
    assert store._scope == "dry-run-a"


def test_advisory_lock_key_is_scope_derived_and_stable() -> None:
    first = FakeServer()
    second = FakeServer()
    make_store(first, "scope-a")
    make_store(second, "scope-a")
    other = FakeServer()
    make_store(other, "scope-b")
    assert lock_key(first) == lock_key(second)
    assert lock_key(first) != lock_key(other)
    assert -(2**63) <= lock_key(first) < 2**63


def test_scope_already_owned_raises_conflict_and_closes_session() -> None:
    server = FakeServer(lock_held=True)
    with pytest.raises(RecoveryConflict, match="already owned"):
        make_store(server)
    assert server.events == ["begin", "rollback", "close"]


def test_connection_failure_is_wrapped() -> None:
    def connect():
        raise psycopg.OperationalError("offline")

    with pytest.raises(RecoveryStoreError, match="acquire PostgreSQL ownership"):
        DryRunStore(connect, "dry-run-a")


def test_autocommit_connection_is_rejected_and_closed() -> None:
    server = FakeServer()
    session = server.session()
    session.autocommit = True
    with pytest.raises(ValueError, match="idle and non-autocommit"):
        DryRunStore(lambda: session, "dry-run-a")
    assert server.events == ["close"]


def test_connection_with_open_transaction_is_rejected_and_closed() -> None:
    server = FakeServer()
    session = server.session()
    session.info = SimpleNamespace(transaction_status=psycopg.pq.TransactionStatus.INTRANS)
    with pytest.raises(ValueError, match="idle and non-autocommit"):
        DryRunStore(lambda: session, "dry-run-a")
    assert server.events == ["close"]


@pytest.mark.parametrize("scope", ["", "   ", "a\x00b"])
def test_invalid_scope_is_rejected(scope: str) -> None:
    server = FakeServer()
    with pytest.raises(ValueError, match="non-empty string without NUL"):
        make_store(server, scope)
    assert server.events == []


# ---------------------------------------------------------------------------
# initialize
# ---------------------------------------------------------------------------


def test_initialize_creates_table_in_one_transaction() -> None:
    server = FakeServer()
    store = make_store(server)
    server.events.clear()
    server.calls.clear()
    store.initialize()
    assert server.events == ["begin", "commit"]
    query = server.calls[0][0]
    assert "CREATE TABLE IF NOT EXISTS dry_run_snapshots_v1" in query
    assert "state JSONB NOT NULL" in query


# ---------------------------------------------------------------------------
# load
# ---------------------------------------------------------------------------


def test_load_returns_none_for_unknown_scope() -> None:
    server = FakeServer()
    store = make_store(server)
    server.result = None
    assert store.load() is None
    query, params = server.calls[-1]
    assert "FROM dry_run_snapshots_v1 WHERE scope = %s" in query
    assert params == ("dry-run-a",)


def test_load_returns_snapshot_with_version_and_state() -> None:
    state = {"positions": {"BTC/USD": 1.5}, "cycle": 3}
    server = FakeServer()
    store = make_store(server)
    server.result = (4, state)
    assert store.load() == Snapshot(4, state)


@pytest.mark.parametrize("row", [(0, {}), (-1, {}), (1.5, {}), (1, "not-a-dict"), (1, None)])
def test_load_rejects_invalid_stored_rows(row: object) -> None:
    server = FakeServer()
    store = make_store(server)
    server.result = row
    with pytest.raises(RecoveryStoreError, match="invalid stored snapshot"):
        store.load()
    # A failed operation must drop the session, never reuse a poisoned one.
    assert server.events[-1] == "close"
    with pytest.raises(RecoveryStoreError, match="closed or failed"):
        store.load()


# ---------------------------------------------------------------------------
# save
# ---------------------------------------------------------------------------


def test_save_creates_a_new_scope_at_expected_version_zero() -> None:
    server = FakeServer()
    store = make_store(server)
    server.result = (1,)
    assert store.save({"cycle": 1}, 0) == 1
    query, params = server.calls[-1]
    assert "INSERT INTO dry_run_snapshots_v1" in query
    assert "ON CONFLICT (scope) DO NOTHING" in query
    assert params == ("dry-run-a", json.dumps({"cycle": 1}))


def test_save_bumps_version_with_compare_and_swap() -> None:
    server = FakeServer()
    store = make_store(server)
    server.result = (5,)
    assert store.save({"cycle": 5}, 4) == 5
    query, params = server.calls[-1]
    assert "UPDATE dry_run_snapshots_v1 SET version = version + 1" in query
    assert params == (json.dumps({"cycle": 5}), "dry-run-a", 4)


def test_save_version_mismatch_is_a_conflict() -> None:
    server = FakeServer()
    store = make_store(server)
    server.result = None
    with pytest.raises(RecoveryConflict, match="version mismatch"):
        store.save({"cycle": 9}, 4)
    assert server.events[-1] == "close"


def test_save_rejects_unexpected_returned_version() -> None:
    server = FakeServer()
    store = make_store(server)
    server.result = (99,)
    with pytest.raises(RecoveryStoreError, match="invalid snapshot version returned"):
        store.save({"cycle": 9}, 4)


def test_save_binds_untrusted_state_as_parameter() -> None:
    malicious = "'; DROP TABLE dry_run_snapshots_v1; --"
    server = FakeServer()
    store = make_store(server)
    server.result = (1,)
    store.save({"note": malicious}, 0)
    query, params = server.calls[-1]
    assert malicious not in query  # only placeholders in the statement
    assert json.loads(str(params[1])) == {"note": malicious}


@pytest.mark.parametrize("state", [{"x": float("nan")}, {"x": float("inf")}, [1, 2], "text", 7])
def test_save_rejects_states_that_are_not_json_objects(state: object) -> None:
    server = FakeServer()
    store = make_store(server)
    before = len(server.calls)
    with pytest.raises((TypeError, ValueError)):
        store.save(state, 0)  # type: ignore[arg-type]
    # Rejected before a transaction is opened.
    assert len(server.calls) == before


@pytest.mark.parametrize("expected_version", [-1, 1.5, "1", None])
def test_save_rejects_invalid_expected_version(expected_version: object) -> None:
    server = FakeServer()
    store = make_store(server)
    before = len(server.calls)
    with pytest.raises(ValueError, match="non-negative integer"):
        store.save({"cycle": 1}, expected_version)  # type: ignore[arg-type]
    assert len(server.calls) == before


# ---------------------------------------------------------------------------
# Failure handling
# ---------------------------------------------------------------------------


def test_query_error_rolls_back_closes_and_wraps() -> None:
    server = FakeServer()
    store = make_store(server)
    server.events.clear()
    server.fail_at = len(server.calls) + 1
    with pytest.raises(RecoveryStoreError, match="commit outcome may be unknown") as error:
        store.load()
    assert isinstance(error.value.__cause__, psycopg.Error)
    assert server.events == ["begin", "rollback", "close"]


def test_commit_error_rolls_back_closes_and_wraps() -> None:
    server = FakeServer()
    store = make_store(server)
    server.events.clear()
    server.result = (1,)
    server.commit_error = True
    with pytest.raises(RecoveryStoreError, match="commit outcome may be unknown") as error:
        store.save({"cycle": 1}, 0)
    assert isinstance(error.value.__cause__, psycopg.Error)
    assert server.events == ["begin", "rollback", "close"]


def test_non_database_errors_keep_their_type_but_drop_the_session() -> None:
    server = FakeServer()
    store = make_store(server)
    server.events.clear()
    server.query_error = ValueError("boom")
    server.fail_at = len(server.calls) + 1
    with pytest.raises(ValueError, match="boom"):
        store.load()
    assert server.events == ["begin", "rollback", "close"]


def test_closed_store_refuses_further_operations() -> None:
    server = FakeServer()
    store = make_store(server)
    store.close()
    store.close()
    assert server.events.count("close") == 1
    for operation in (store.initialize, store.load):
        with pytest.raises(RecoveryStoreError, match="closed or failed"):
            operation()
    with pytest.raises(RecoveryStoreError, match="closed or failed"):
        store.save({"cycle": 1}, 0)


def test_close_failure_is_logged_not_raised(caplog) -> None:
    server = FakeServer()
    server.close_error = psycopg.OperationalError("close failed")
    store = make_store(server)
    with caplog.at_level(logging.ERROR, logger="src.dry_run_safety_store"):
        store.close()
    assert "session ownership release is uncertain" in caplog.text
    assert store._conn is None


def test_context_manager_releases_ownership() -> None:
    server = FakeServer()
    with make_store(server) as store:
        assert store._conn is not None
    assert store._conn is None
    assert server.events[-1] == "close"
