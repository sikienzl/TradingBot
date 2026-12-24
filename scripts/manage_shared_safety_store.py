#!/usr/bin/env python3
"""Inspect and maintain the cluster-wide shared safety store.

Audit point 4 makes the shared risk row the thing that authorises an order, and
audit point 6 makes it the only kill switch every node can see. That state must
never be edited with ``psql`` by hand, so this command is the supported way to
create the schema, seed the first row, read what the cluster currently believes,
latch or release the switch, and resolve an order reservation the bot could not
confirm.

The command reuses the bot's own configuration loader, so it always talks to the
store the bot on this host would talk to, and it refuses to run at all when
shared safety is disabled: on the single-Pi and x86-64 profiles the risk state
is a host-local file pair and there is nothing here to manage.

Fail-closed rules, in the order they are enforced:

* ``seed`` never replaces an existing row and only accepts a state that is
  readable, present and recent - a neutral reset needs an explicit
  acknowledgement plus the anchor value it writes;
* ``clear`` and ``release-pending`` are operator-only and require a reason;
* a pending reservation is never expired automatically, because a timeout must
  not be what permits a duplicate order - it is released here only after the
  operator has reconciled the order with the exchange;
* nothing in this command ever submits, cancels or retries an exchange order.

``status`` exits 0 when the store answers and its state could authorise an
order, and 1 when it cannot, so it can be used by an operator script.
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from dotenv import load_dotenv

from src.live_staging_readiness import safety_config_from_env
from src.risk_state import (
    RiskState,
    read_risk_state,
    risk_state_age_seconds,
)
from src.shared_safety_config import (
    SAFETY_MODES,
    SharedSafetyConfigError,
    SharedSafetySettings,
    load_shared_safety_settings,
)
from src.shared_safety_health import health_age_seconds, read_health_marker
from src.shared_safety_store import (
    KillSwitchSnapshot,
    SafetyStoreError,
    SafetyStoreSnapshot,
    SharedSafetyCoordinator,
    snapshot_age_seconds,
)

#: Mutating subcommands: they change state every node acts on.
MUTATING_COMMANDS = frozenset(
    {"init", "seed", "latch", "clear", "release-pending"}
)


class CliError(RuntimeError):
    """A refusal to act, reported as a one-line operator message."""


# --- configuration ----------------------------------------------------------


def _settings(args: argparse.Namespace) -> SharedSafetySettings:
    """Resolve the store this host's bot would use, or refuse to guess.

    ``--mode`` selects a different scope of the same store, which is how a
    paper shadow process is managed without touching the live account's row.
    """
    try:
        settings = load_shared_safety_settings(safety_config_from_env())
    except SharedSafetyConfigError as exc:
        raise CliError(
            f"shared safety is not usable on this host: {exc}"
        ) from exc
    if getattr(args, "mode", None):
        settings = replace(settings, mode=args.mode)
    if not settings.enabled:
        raise CliError(
            "shared safety is disabled here: the risk state and the kill "
            "switch are the host-local files of this machine, so there is no "
            "shared store to manage. Set "
            "TRADING_CLUSTER_SHARED_SAFETY_ENABLED on a cluster node."
        )
    return settings


def build_coordinator(args: argparse.Namespace) -> SharedSafetyCoordinator:
    """Coordinator for the resolved settings, with the PostgreSQL backend."""
    settings = _settings(args)
    from src.shared_safety_store import PostgresSafetyBackend

    try:
        backend = PostgresSafetyBackend(settings)
    except SafetyStoreError as exc:
        raise CliError(str(exc)) from exc
    return SharedSafetyCoordinator(backend, settings)


# --- output helpers ---------------------------------------------------------


def _fmt_datetime(value: datetime | None) -> str:
    return "-" if value is None else value.astimezone(UTC).isoformat(timespec="seconds")


def _fmt_age(age_seconds: float | None) -> str:
    return "unknown" if age_seconds is None else f"{age_seconds:.0f}s"


def _describe_scope(settings: SharedSafetySettings) -> list[str]:
    return [
        f"store: PostgreSQL schema {settings.schema}",
        (f"scope: account={settings.account_id} mode={settings.mode} "
         f"venue={settings.venue}"),
        f"state age limit: {settings.max_state_age_seconds}s",
    ]


def _describe_snapshot(snapshot: SafetyStoreSnapshot, settings: SharedSafetySettings) -> list[str]:
    """The counters every node shares, exactly as the store holds them."""
    age = snapshot_age_seconds(snapshot)
    state = snapshot.state
    lines = [
        (f"risk state: revision {snapshot.revision} updated "
         f"{_fmt_datetime(snapshot.updated_utc)} (age {_fmt_age(age)}, "
         f"limit {settings.max_state_age_seconds}s)"),
    ]
    if snapshot.unreadable:
        lines.append("  UNREADABLE: the stored payload does not parse")
    if snapshot.stale:
        lines.append("  STALE: older than the configured limit")
    anchor = (
        f"{state.anchor_date.isoformat()} at {state.anchor_value:.2f}"
        if state.anchor_date else "not anchored"
    )
    lines.append(f"  daily anchor: {anchor}")
    lines.append(f"  consecutive losses: {state.consecutive_losses}")
    lines.append(f"  BUY pause until: {_fmt_datetime(state.buy_pause_until_utc)}")
    lines.append(f"  BUY budget entries: {len(state.buy_timestamps_utc or [])}")
    for coin, timestamp in sorted((state.last_sell_timestamps_utc or {}).items()):
        lines.append(f"  last SELL {coin}: {_fmt_datetime(timestamp)}")
    lines.append(
        f"  pending reservation: {snapshot.pending_client_order_id or '-'}")
    return lines


def _describe_switch(switch: KillSwitchSnapshot) -> list[str]:
    if not switch.readable:
        return [f"kill switch: UNKNOWN ({switch.reason})"]
    if switch.active:
        return [
            (f"kill switch: ACTIVE ({switch.reason or 'reason unknown'}) "
             f"since {_fmt_datetime(switch.updated_utc)}"),
            "  every node blocks new orders until an operator clears it",
        ]
    return [f"kill switch: clear (since {_fmt_datetime(switch.updated_utc)})"]


def _describe_marker(settings: SharedSafetySettings) -> list[str]:
    """What monitoring currently sees, from the marker the bot publishes."""
    health = read_health_marker(settings.health_file)
    if health is None:
        return [f"monitoring marker: absent or unreadable at {settings.health_file}"]
    return [
        (f"monitoring marker: {settings.health_file} "
         f"(age {_fmt_age(health_age_seconds(health))}, "
         f"store_up={health.store_up} state_present={health.state_present} "
         f"state_fresh={health.state_fresh} "
         f"kill_switch_active={health.kill_switch_active} "
         f"pending_order={health.pending_order})"),
    ]


def _safe_status(coordinator: SharedSafetyCoordinator) -> str:
    reachable, reach_detail = coordinator.store_reachable()
    if not reachable:
        return f"store unreachable: {reach_detail}"
    schema_ready, schema_detail = coordinator.schema_ready()
    if not schema_ready:
        return f"schema not ready: {schema_detail}"
    try:
        snapshot = coordinator.read_snapshot()
    except SafetyStoreError as exc:
        return str(exc)
    switch = coordinator.kill_switch_snapshot()
    if switch.active:
        return f"kill switch active: {switch.reason or 'reason unknown'}"
    if snapshot.unreadable:
        return "risk state unreadable"
    if snapshot.stale:
        return "risk state stale"
    if snapshot.pending_client_order_id:
        return f"unresolved reservation {snapshot.pending_client_order_id}"
    return "ok"


# --- commands ---------------------------------------------------------------


def command_status(args: argparse.Namespace) -> int:
    coordinator = build_coordinator(args)
    settings = coordinator.settings
    lines = _describe_scope(settings)
    reachable, reach_detail = coordinator.store_reachable()
    schema_ready, schema_detail = coordinator.schema_ready()
    lines.append(f"store reachable: {'yes' if reachable else 'no'} ({reach_detail})")
    lines.append(f"safety schema: {'ready' if schema_ready else 'incomplete'} "
                 f"({schema_detail})")
    switch = coordinator.kill_switch_snapshot()
    lines.extend(_describe_switch(switch))
    try:
        snapshot = coordinator.read_snapshot()
        lines.extend(_describe_snapshot(snapshot, settings))
    except SafetyStoreError as exc:
        lines.append(f"risk state: {exc}")
    lines.extend(_describe_marker(settings))
    reason = _safe_status(coordinator)
    lines.append(f"verdict: {reason}")
    print("\n".join(lines))
    return 0 if reason == "ok" else 1


def command_init(args: argparse.Namespace) -> int:
    coordinator = build_coordinator(args)
    settings = coordinator.settings
    _confirm(args, f"create the safety tables of schema {settings.schema}?")
    coordinator.initialize_schema()
    ready, detail = coordinator.schema_ready()
    print(f"safety schema: {'ready' if ready else 'incomplete'} ({detail})")
    print(
        "No risk state row was created: seed it with "
        "'seed --risk-state-file <path>' so the shared daily-loss anchor starts "
        "from a reconciled history."
    )
    return 0 if ready else 1


def _seed_from_file(path: str, settings: SharedSafetySettings,
                    *, allow_stale: bool) -> RiskState:
    """A local risk-state file, accepted only when it is trustworthy.

    The first shared row inherits the daily-loss anchor and the hourly BUY
    budget, so seeding from a corrupt, absent or ancient file would hand every
    node a budget that was never earned. A file with no timestamp at all is
    treated as stale for the same reason.
    """
    state = read_risk_state(path)
    if state.unreadable:
        raise CliError(
            f"local risk state {path} is unreadable; refusing to seed from it"
        )
    if not state.restored:
        raise CliError(
            f"local risk state {path} does not exist; seed from the file the "
            "bot last wrote, or use --neutral with an explicit acknowledgement"
        )
    age = risk_state_age_seconds(state)
    if not allow_stale and (
        age is None or age > float(settings.max_state_age_seconds)
    ):
        raise CliError(
            f"local risk state {path} is {_fmt_age(age)} old "
            f"(limit {settings.max_state_age_seconds}s); reconcile the bot "
            "first, or pass --allow-stale after verifying the exchange state"
        )
    return state


def command_seed(args: argparse.Namespace) -> int:
    coordinator = build_coordinator(args)
    settings = coordinator.settings
    if args.risk_state_file:
        state = _seed_from_file(
            str(args.risk_state_file), settings, allow_stale=args.allow_stale)
        source = f"local risk state {args.risk_state_file}"
    else:
        if not args.confirm_neutral:
            raise CliError(
                "a neutral seed starts the shared state with no daily-loss "
                "anchor history and an empty BUY budget; confirm the exchange "
                "position and fills are reconciled, then pass --confirm-neutral"
            )
        state = RiskState(anchor_value=args.anchor_value)
        source = f"neutral state with anchor value {args.anchor_value:.2f}"
    _confirm(args, f"seed the shared risk state of {settings.account_id}/"
                   f"{settings.mode}/{settings.venue} from {source}?")
    snapshot = coordinator.seed(state)
    print(f"seeded from {source}")
    print("\n".join(_describe_snapshot(snapshot, settings)))
    return 0


def command_latch(args: argparse.Namespace) -> int:
    coordinator = build_coordinator(args)
    settings = coordinator.settings
    _confirm(args, f"latch the shared kill switch for {settings.account_id}/"
                   f"{settings.mode}/{settings.venue}?")
    coordinator.activate_kill_switch(args.reason)
    print("\n".join(_describe_switch(coordinator.kill_switch_snapshot())))
    print("New orders are blocked on every node until 'clear' is run.")
    return 0


def command_clear(args: argparse.Namespace) -> int:
    coordinator = build_coordinator(args)
    switch = coordinator.kill_switch_snapshot()
    if not switch.readable:
        raise CliError(
            f"the shared kill switch state cannot be read: {switch.reason}; "
            "fix the store before releasing the switch"
        )
    if not switch.active:
        print("shared kill switch is already clear; nothing changed")
        return 0
    _confirm(args, f"release the shared kill switch "
                   f"(currently: {switch.reason or 'reason unknown'})?")
    released = coordinator.clear_kill_switch(args.reason)
    print("\n".join(_describe_switch(released)))
    print("Ordering stays subject to the risk state, the readiness gate and "
          "the execution lease.")
    return 0


def command_release_pending(args: argparse.Namespace) -> int:
    coordinator = build_coordinator(args)
    settings = coordinator.settings
    snapshot = coordinator.read_snapshot(require_fresh=False)
    pending = snapshot.pending_client_order_id
    if pending is None:
        print("no order reservation is pending; nothing changed")
        return 0
    if pending != args.client_order_id:
        raise CliError(
            f"the pending reservation is {pending}, not "
            f"{args.client_order_id}; release the id the store actually holds"
        )
    _confirm(args, f"release the reservation of {pending}? Only do this after "
                   "the order has been reconciled against the exchange.")
    coordinator.abort_known_rejection(pending)
    after = coordinator.read_snapshot(require_fresh=False)
    print(f"released reservation {pending}")
    print("\n".join(_describe_snapshot(after, settings)))
    return 0


# --- argument handling ------------------------------------------------------


def _confirm(args: argparse.Namespace, prompt: str) -> None:
    """Interactive confirmation for a state change every node can see."""
    if getattr(args, "yes", False):
        return
    if not sys.stdin.isatty():
        raise CliError(f"refusing to run without --yes: {prompt}")
    try:
        answer = input(f"{prompt} [y/N] ").strip().lower()
    except EOFError:
        answer = ""
    if answer not in ("y", "yes"):
        raise CliError(f"aborted: {prompt}")


def _add_reason(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--reason", required=True,
        help="why this change is made; stored with the record",
    )


def _global_options() -> argparse.ArgumentParser:
    """Options accepted before *and* after the subcommand.

    The ``SUPPRESS`` defaults keep a subparser from overwriting a value the main
    parser already parsed, which is what makes ``--yes latch`` and
    ``latch --yes`` behave identically.
    """
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument(
        "--mode", choices=SAFETY_MODES, default=argparse.SUPPRESS,
        help="safety scope to manage instead of the one this host's DRY_RUN "
        "implies, so a paper shadow process can be managed without touching "
        "the live scope",
    )
    parser.add_argument(
        "--yes", action="store_true", default=argparse.SUPPRESS,
        help="do not ask for confirmation (required in non-interactive use)",
    )
    return parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    options = _global_options()
    parser._add_container_actions(options)
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser(
        "status", parents=[options],
        help="print the shared state, switch and monitoring marker")
    subparsers.add_parser(
        "init", parents=[options],
        help="create the safety tables when absent (never a risk row)")

    seed = subparsers.add_parser(
        "seed", parents=[options], help="create the first risk state row")
    source = seed.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--risk-state-file", type=Path,
        help="host-local risk state to seed from; must be readable, present "
        "and recent",
    )
    source.add_argument(
        "--neutral", action="store_true",
        help="seed an empty state; requires --confirm-neutral and only after "
        "the exchange position and fills were reconciled",
    )
    seed.add_argument(
        "--anchor-value", type=float, default=0.0,
        help="daily-loss anchor to write with --neutral",
    )
    seed.add_argument("--confirm-neutral", action="store_true",
                      help="acknowledge that a neutral seed erases risk history")
    seed.add_argument(
        "--allow-stale", action="store_true",
        help="seed from a local state older than the freshness limit",
    )

    latch = subparsers.add_parser(
        "latch", parents=[options], help="engage the shared kill switch")
    _add_reason(latch)
    clear = subparsers.add_parser(
        "clear", parents=[options], help="release the shared kill switch")
    _add_reason(clear)

    release = subparsers.add_parser(
        "release-pending", parents=[options],
        help="release an order reservation the bot could not resolve")
    release.add_argument("--client-order-id", required=True,
                         help="the reservation id 'status' reports")
    _add_reason(release)
    return parser


def _dispatch(args: argparse.Namespace) -> int:
    handlers: dict[str, Any] = {
        "status": command_status,
        "init": command_init,
        "seed": command_seed,
        "latch": command_latch,
        "clear": command_clear,
        "release-pending": command_release_pending,
    }
    return int(handlers[args.command](args))


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    load_dotenv()
    try:
        return _dispatch(args)
    except (CliError, SafetyStoreError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
