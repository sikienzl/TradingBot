"""Read-only live-staging readiness checks.

This module never creates, modifies or cancels exchange orders. It combines
configuration, scorecard, kill-switch, reconciliation and cluster-lease checks
that must pass before a live-trading rollout can be attempted.
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from src.fill_reconciliation import (
    reconcile_journal_fills,
    resolve_reconciliation_config,
)
from src.scorecard_gate import scorecard_gate_settings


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

    from src.risk_state import read_risk_state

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

    return checks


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


def run_staging_readiness(exchange: Any | None = None) -> list[ReadinessCheck]:
    checks = check_configuration()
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
