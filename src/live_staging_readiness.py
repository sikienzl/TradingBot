"""Read-only live-staging readiness checks.

This module never creates, modifies or cancels exchange orders. It combines
configuration, scorecard, kill-switch, reconciliation and cluster-lease checks
that must pass before a live-trading rollout can be attempted.

When the cluster shared safety store is enabled the effective risk state is the
database row, not this host's files, so the local risk-state checks are replaced
by :func:`check_shared_safety`. A missing, stale or unreadable shared state
fails readiness; a disabled store keeps the previous local checks and never
fails a cluster process over a snapshot it deliberately does not use.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from src.data_staleness import latest_market_timestamp
from src.fill_reconciliation import (
    reconcile_journal_fills,
    resolve_reconciliation_config,
)
from src.scorecard_gate import scorecard_gate_settings
from src.shared_safety_config import (
    SharedSafetyConfigError,
    SharedSafetySettings,
    load_shared_safety_settings,
)
from src.shared_safety_store import (
    SafetyStateMissing,
    SafetyStoreError,
    SharedSafetyCoordinator,
    build_shared_safety_coordinator,
    snapshot_age_seconds,
)


@dataclass(frozen=True)
class ReadinessCheck:
    name: str
    passed: bool
    detail: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


def check_configuration() -> list[ReadinessCheck]:
    checks: list[ReadinessCheck] = []

    dry_run = _env_bool("DRY_RUN", True)
    simulate_data = _env_bool("SIMULATE_DATA", False)
    checks.append(ReadinessCheck(
        "live_mode_enabled",
        not dry_run,
        "DRY_RUN=false configured for live mode" if not dry_run else "DRY_RUN=true disables live mode",
    ))
    checks.append(ReadinessCheck(
        "simulation_data_disabled",
        not simulate_data,
        "SIMULATE_DATA=false for live exchange data" if not simulate_data
        else "SIMULATE_DATA=true conflicts with live-trading readiness",
    ))

    exchange = os.getenv("EXCHANGE_NAME", "kraken").strip().lower()
    checks.append(ReadinessCheck(
        "kraken_exchange",
        exchange == "kraken",
        f"exchange={exchange}",
    ))

    api_key = os.getenv("KRAKEN_API_KEY", "").strip()
    api_secret = os.getenv("KRAKEN_API_SECRET", "").strip()
    checks.append(ReadinessCheck(
        "kraken_credentials",
        bool(api_key and api_secret),
        "KRAKEN_API_KEY and KRAKEN_API_SECRET are configured"
        if api_key and api_secret else "Kraken credentials are missing",
    ))

    kill_switch = Path(os.getenv("TRADING_KILL_SWITCH_FILE", ".trading_kill_switch")).resolve()
    checks.append(ReadinessCheck(
        "kill_switch_clear",
        not kill_switch.exists(),
        f"kill switch clear: {kill_switch}" if not kill_switch.exists()
        else f"kill switch is active: {kill_switch}",
    ))

    reconciliation = resolve_reconciliation_config()
    checks.append(ReadinessCheck(
        "fill_reconciliation_enabled",
        reconciliation.enabled,
        "fill reconciliation is enabled" if reconciliation.enabled
        else "TRADING_FILL_RECONCILIATION_ENABLED is disabled",
    ))

    checks.extend(
        [] if shared_safety_enabled() else _local_risk_state_checks())

    recording_enabled = _env_bool("RECORDING_ENABLED", False)
    checks.append(ReadinessCheck(
        "recorder_marker",
        recording_enabled,
        "market recorder is enabled" if recording_enabled
        else "RECORDING_ENABLED is not true",
    ))

    return checks


def _local_risk_state_checks() -> list[ReadinessCheck]:
    """The host-local risk-state checks, used when shared safety is disabled.

    These four checks describe a file on this machine. With the cluster safety
    store enabled the effective risk state is the database row and the local
    snapshot is intentionally unused, so reporting it would fail a cluster
    process over a file it deliberately does not maintain.
    """
    from src.risk_state import read_risk_state

    checks: list[ReadinessCheck] = []
    risk_state_path = os.getenv("TRADING_RISK_STATE_FILE", ".trading_risk_state.json")
    risk_state = read_risk_state(risk_state_path)
    checks.append(ReadinessCheck(
        "risk_state_readable",
        not risk_state.unreadable,
        "risk state is missing or readable" if not risk_state.unreadable
        else f"risk state is unreadable or invalid: {risk_state_path}",
    ))

    risk_path = Path(risk_state_path)
    if risk_path.exists():
        risk_writable = risk_path.is_file() and os.access(risk_path, os.R_OK | os.W_OK)
    else:
        risk_writable = risk_path.parent.exists() and os.access(
            risk_path.parent, os.W_OK | os.X_OK
        )
    checks.append(ReadinessCheck(
        "risk_state_writable",
        risk_writable,
        f"risk state can be updated: {risk_state_path}" if risk_writable
        else f"risk state cannot be updated: {risk_state_path}",
    ))

    checks.append(ReadinessCheck(
        "risk_state_file_exists",
        risk_path.is_file(),
        f"Risk state file exists: {risk_path}" if risk_path.is_file()
        else "Risk state file is missing",
    ))

    risk_age_fresh = False
    if risk_path.is_file():
        try:
            payload = json.loads(risk_path.read_text(encoding="utf-8"))
            stamp = payload.get("last_update") if isinstance(payload, dict) else None
            if isinstance(stamp, str):
                parsed = datetime.fromisoformat(stamp)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                age = max(0.0, (datetime.now(UTC) - parsed.astimezone(UTC)).total_seconds())
            else:
                age = max(0.0, datetime.now(UTC).timestamp() - risk_path.stat().st_mtime)
            try:
                max_age = float(os.getenv("TRADING_RISK_STATE_MAX_AGE_SECONDS", "86400"))
            except ValueError:
                max_age = 86400.0
            risk_age_fresh = age <= max(0.0, max_age)
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            risk_age_fresh = False
    checks.append(ReadinessCheck(
        "risk_state_age",
        risk_age_fresh,
        "Risk state is fresh" if risk_age_fresh else "Risk state is stale",
    ))
    return checks


def safety_config_from_env() -> SimpleNamespace:
    """The ``bot_config`` attributes the shared-safety loader reads.

    Readiness runs as a standalone script without a bot instance, so it rebuilds
    exactly the attributes :func:`load_shared_safety_settings` inspects. Keeping
    the names identical to ``BotConfig`` is what makes the report describe the
    same choice the bot would make. The operator CLI uses the same builder, so
    ``scripts/manage_shared_safety_store.py`` and the readiness report can never
    disagree about which store is authoritative on this host.
    """
    return SimpleNamespace(
        dry_run=_env_bool("DRY_RUN", True),
        exchange_name=os.getenv("EXCHANGE_NAME", "kraken").strip().lower(),
        risk_state_file=os.getenv("TRADING_RISK_STATE_FILE", ".trading_risk_state.json"),
        kill_switch_file=os.getenv("TRADING_KILL_SWITCH_FILE", ".trading_kill_switch"),
        cluster_execution_lease_enabled=_env_bool(
            "TRADING_CLUSTER_EXECUTION_LEASE_ENABLED", False),
        cluster_execution_lease_database_url=os.getenv(
            "TRADING_CLUSTER_EXECUTION_LEASE_DATABASE_URL", "").strip(),
        execution_account_id=os.getenv("TRADING_EXECUTION_ACCOUNT_ID", "").strip(),
    )


def shared_safety_enabled() -> bool:
    """Whether the cluster safety store replaces this host's risk-state files.

    An invalid shared-safety configuration counts as enabled: the operator did
    ask for a shared store, so the local snapshot is not the risk state and must
    not be presented as one. :func:`check_shared_safety` turns the same error
    into failed checks, so readiness still fails closed.
    """
    try:
        return load_shared_safety_settings(safety_config_from_env()).enabled
    except SharedSafetyConfigError:
        return True


#: The shared-safety checks, in reporting order.
_SHARED_SAFETY_CHECK_NAMES: tuple[str, ...] = (
    "shared_safety_configured",
    "shared_safety_reachable",
    "shared_safety_schema_ready",
    "shared_safety_state_present",
    "shared_safety_state_readable",
    "shared_safety_state_fresh",
    "shared_kill_switch_clear",
    "shared_safety_pending_order_clear",
)


def check_shared_safety() -> list[ReadinessCheck]:
    """Checks for the cluster-wide safety store, empty when it is disabled.

    Every check fails closed: an unreachable store, an absent schema, a missing,
    unreadable or stale risk row, an unreadable kill switch or an unresolved
    order reservation all block a live rollout, because none of them leaves the
    process able to answer "is the shared state safe to trade against?".
    """
    config = safety_config_from_env()
    try:
        settings = load_shared_safety_settings(config)
    except SharedSafetyConfigError as exc:
        reason = f"shared safety configuration is invalid: {exc}"
        return [
            ReadinessCheck(
                name,
                False,
                reason if name == "shared_safety_configured"
                else f"not evaluated: {reason}",
            )
            for name in _SHARED_SAFETY_CHECK_NAMES
        ]
    if not settings.enabled:
        return []

    coordinator = build_shared_safety_coordinator(config)
    reachable, reach_detail = coordinator.store_reachable()
    schema_ready, schema_detail = coordinator.schema_ready()
    checks = [
        ReadinessCheck(
            "shared_safety_configured",
            True,
            f"shared safety enabled (mode={settings.mode}, "
            f"account={settings.account_id}, schema={settings.schema})",
        ),
        ReadinessCheck("shared_safety_reachable", reachable, reach_detail),
        ReadinessCheck("shared_safety_schema_ready", schema_ready, schema_detail),
    ]
    checks.extend(_shared_safety_state_checks(coordinator, settings))
    return checks


@dataclass(frozen=True)
class _SharedSafetyState:
    """Outcome of the one shared-state readiness read."""

    present: bool
    readable: bool
    fresh: bool
    detail: str
    age_seconds: float | None
    pending_client_order_id: str | None


def _read_shared_state(
    coordinator: SharedSafetyCoordinator, settings: SharedSafetySettings
) -> _SharedSafetyState:
    """Translate one store read into readiness answers, never raising.

    :meth:`SharedSafetyCoordinator.read_snapshot` is used instead of
    ``refresh`` on purpose: ``refresh`` raises for exactly the conditions
    readiness has to name separately - missing, unreadable and stale are three
    different operator actions - while the preflight keeps using ``refresh``.
    Freshness is compared against the configured limit here rather than taken
    from the snapshot flag, so the report states the threshold it applied.
    """
    try:
        snapshot = coordinator.read_snapshot()
    except SafetyStateMissing as exc:
        return _SharedSafetyState(False, False, False, str(exc), None, None)
    except SafetyStoreError as exc:
        return _SharedSafetyState(
            False, False, False, f"shared risk state cannot be read: {exc}",
            None, None,
        )
    age = snapshot_age_seconds(snapshot)
    readable = not snapshot.unreadable
    return _SharedSafetyState(
        present=readable and snapshot.state.restored,
        readable=readable,
        fresh=(
            readable
            and age is not None
            and age <= float(settings.max_state_age_seconds)
        ),
        detail=f"shared risk state revision {snapshot.revision}",
        age_seconds=age,
        pending_client_order_id=snapshot.pending_client_order_id,
    )


def _shared_safety_state_checks(
    coordinator: SharedSafetyCoordinator,
    settings: SharedSafetySettings,
) -> list[ReadinessCheck]:
    state = _read_shared_state(coordinator, settings)
    switch = coordinator.kill_switch_snapshot()

    age_detail = (
        f"shared risk state is {state.age_seconds:.0f}s old "
        f"(limit {settings.max_state_age_seconds}s)"
        if state.age_seconds is not None
        else "shared risk state has no usable timestamp"
    )
    if switch.readable:
        kill_detail = (
            f"shared kill switch is active: {switch.reason or 'reason unknown'}"
            if switch.active else "shared kill switch is clear"
        )
    else:
        kill_detail = f"shared kill switch state is unknown: {switch.reason}"

    return [
        ReadinessCheck("shared_safety_state_present", state.present, state.detail),
        ReadinessCheck(
            "shared_safety_state_readable", state.readable,
            "shared risk state parses" if state.readable else state.detail),
        ReadinessCheck(
            "shared_safety_state_fresh", state.fresh,
            age_detail if state.readable else state.detail),
        ReadinessCheck("shared_kill_switch_clear", not switch.active, kill_detail),
        ReadinessCheck(
            "shared_safety_pending_order_clear",
            state.readable and state.pending_client_order_id is None,
            "no unresolved order reservation" if state.readable else state.detail,
        ),
    ]


def check_scorecard() -> ReadinessCheck:
    settings = scorecard_gate_settings()
    status = settings.evaluate()
    detail = status.reason
    if status.allowed:
        detail = (
            f"fresh GO verdict accepted"
            f"{f' (age={status.age_seconds:.0f}s)' if status.age_seconds is not None else ''}"
        )
    return ReadinessCheck("fresh_go_scorecard", status.allowed, detail)


def check_cluster_lease() -> ReadinessCheck:
    enabled = _env_bool("TRADING_CLUSTER_EXECUTION_LEASE_ENABLED", False)
    if not enabled:
        return ReadinessCheck(
            "cluster_lease",
            True,
            "cluster lease is disabled; keep exactly one execution owner",
        )

    database_url = os.getenv("TRADING_CLUSTER_EXECUTION_LEASE_DATABASE_URL", "").strip()
    account_id = os.getenv("TRADING_EXECUTION_ACCOUNT_ID", "").strip()
    if not database_url or not account_id:
        return ReadinessCheck(
            "cluster_lease",
            False,
            "cluster lease is enabled but database URL or account ID is missing",
        )

    from src.execution_owner import ExecutionOwnerLock, PostgresAdvisoryExecutionLease

    lock = ExecutionOwnerLock(
        os.getenv("TRADING_EXECUTION_LOCK_FILE", ".trading_execution.lock"),
        PostgresAdvisoryExecutionLease(database_url, account_id),
    )
    try:
        lock.acquire()
        lock.assert_owned()
    except Exception as exc:  # noqa: BLE001 - readiness checks fail closed
        return ReadinessCheck("cluster_lease", False, f"lease check failed: {exc}")
    finally:
        lock.release()
    return ReadinessCheck(
        "cluster_lease",
        True,
        "PostgreSQL execution lease acquired, verified and released",
    )


def _check_exchange_balance(exchange: Any) -> ReadinessCheck:
    try:
        balance = exchange.fetch_balance()
        if not isinstance(balance, dict):
            raise TypeError("unexpected balance response")

        base_currency = os.getenv("BASE_CURRENCY", "EUR").strip().upper()
        base_balance = balance.get(base_currency)
        if isinstance(base_balance, dict):
            value = base_balance.get("free")
            if value is None:
                value = base_balance.get("total")
        else:
            free_balance = balance.get("free")
            value = free_balance.get(base_currency) if isinstance(free_balance, dict) else None

        if not isinstance(value, (int, float)):
            raise TypeError(f"base-currency balance missing or invalid: {base_currency}")
        if value < 0:
            raise ValueError(f"base-currency balance is negative: {base_currency}")
        return ReadinessCheck(
            "exchange_balance",
            True,
            f"private balance query succeeded ({base_currency} balance available)",
        )
    except Exception as exc:  # noqa: BLE001 - readiness checks fail closed
        return ReadinessCheck("exchange_balance", False, f"balance query failed: {exc}")


def check_exchange(exchange: Any | None = None) -> list[ReadinessCheck]:
    checks: list[ReadinessCheck] = []
    if exchange is None:
        try:
            import ccxt

            exchange = ccxt.kraken({
                "apiKey": os.getenv("KRAKEN_API_KEY", ""),
                "secret": os.getenv("KRAKEN_API_SECRET", ""),
                "enableRateLimit": True,
                "timeout": int(os.getenv("EXCHANGE_TIMEOUT_MS", "30000")),
            })
        except Exception as exc:  # noqa: BLE001 - readiness checks fail closed
            checks.append(ReadinessCheck("exchange_client", False, f"client unavailable: {exc}"))
            return checks

    try:
        exchange.load_markets()
        checks.append(ReadinessCheck("exchange_markets", True, "market metadata loaded"))
    except Exception as exc:  # noqa: BLE001 - readiness checks fail closed
        checks.append(ReadinessCheck("exchange_markets", False, f"market load failed: {exc}"))

    checks.append(_check_exchange_balance(exchange))

    try:
        open_orders = exchange.fetch_open_orders()
        if not isinstance(open_orders, list):
            raise TypeError("unexpected open-order response")
        checks.append(ReadinessCheck(
            "open_orders_query",
            True,
            f"open-order query succeeded ({len(open_orders)} open)",
        ))
    except Exception as exc:  # noqa: BLE001 - readiness checks fail closed
        checks.append(ReadinessCheck("open_orders_query", False, f"open-order query failed: {exc}"))

    return checks


def check_reconciliation(exchange: Any | None = None) -> ReadinessCheck:
    config = resolve_reconciliation_config()
    if not config.enabled:
        return ReadinessCheck(
            "journal_reconciliation",
            False,
            "TRADING_FILL_RECONCILIATION_ENABLED is disabled",
        )

    report = reconcile_journal_fills(config, exchange=exchange)
    if not report.complete:
        return ReadinessCheck(
            "journal_reconciliation",
            False,
            f"reconciliation incomplete: {report.reason}",
        )
    if report.has_mismatches:
        return ReadinessCheck(
            "journal_reconciliation",
            False,
            "reconciliation found quantity, fee or unmatched-order differences",
        )
    return ReadinessCheck(
        "journal_reconciliation",
        True,
        f"reconciliation complete; checked {report.orders} live order(s)",
    )


def check_market_data(now: datetime | None = None) -> list[ReadinessCheck]:
    """Require a configured, present and fresh public market recorder dataset."""
    checks: list[ReadinessCheck] = []
    raw_dir = os.getenv("TRADING_MARKET_DATA_DIR", "").strip()
    if not raw_dir:
        checks.append(ReadinessCheck(
            "market_data_configured",
            False,
            "TRADING_MARKET_DATA_DIR is not configured",
        ))
        checks.append(ReadinessCheck(
            "market_data_fresh",
            False,
            "market data freshness cannot be checked",
        ))
        return checks

    market_dir = Path(raw_dir).resolve()
    if not market_dir.is_dir():
        checks.append(ReadinessCheck(
            "market_data_configured",
            False,
            f"market data directory is missing: {market_dir}",
        ))
        checks.append(ReadinessCheck(
            "market_data_fresh",
            False,
            "market data freshness cannot be checked",
        ))
        return checks

    ticker_path = market_dir / "tickers.csv"
    candle_path = market_dir / "candles_1m.csv"
    present = ticker_path.is_file() and candle_path.is_file()
    checks.append(ReadinessCheck(
        "market_data_configured",
        present,
        f"market recorder files present: {market_dir}" if present
        else f"market recorder files missing in: {market_dir}",
    ))

    if not present:
        checks.append(ReadinessCheck(
            "market_data_fresh",
            False,
            "market data freshness cannot be checked",
        ))
        return checks

    latest = latest_market_timestamp(market_dir)
    if latest is None:
        checks.append(ReadinessCheck(
            "market_data_fresh",
            False,
            "market recorder files have no parseable timestamp",
        ))
        return checks

    reference = now or datetime.now(UTC)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=UTC)
    reference = reference.astimezone(UTC)
    age_seconds = max(0.0, (reference - latest).total_seconds())
    try:
        max_age = float(os.getenv(
            "TRADING_MARKET_DATA_MAX_AGE_SECONDS",
            "900",
        ))
    except ValueError:
        max_age = 900.0
    if max_age < 0:
        max_age = 900.0

    checks.append(ReadinessCheck(
        "market_data_fresh",
        age_seconds <= max_age,
        f"latest market data is {age_seconds:.0f}s old"
        if age_seconds <= max_age
        else f"latest market data is stale: {age_seconds:.0f}s old",
    ))
    return checks


def run_staging_readiness(exchange: Any | None = None) -> list[ReadinessCheck]:
    checks = check_configuration()
    checks.extend(check_shared_safety())
    checks.extend(check_market_data())
    checks.append(check_scorecard())
    checks.append(check_cluster_lease())

    if exchange is None:
        exchange = _build_exchange()
    if exchange is None:
        checks.append(ReadinessCheck("exchange_client", False, "exchange client unavailable"))
    else:
        checks.extend(check_exchange(exchange))

    checks.append(check_reconciliation(exchange))
    return checks


def readiness_ready(checks: list[ReadinessCheck]) -> bool:
    return all(check.passed for check in checks)


def _build_exchange() -> Any | None:
    try:
        import ccxt

        return ccxt.kraken({
            "apiKey": os.getenv("KRAKEN_API_KEY", ""),
            "secret": os.getenv("KRAKEN_API_SECRET", ""),
            "enableRateLimit": True,
            "timeout": int(os.getenv("EXCHANGE_TIMEOUT_MS", "30000")),
        })
    except Exception:  # noqa: BLE001 - readiness checks fail closed
        return None
