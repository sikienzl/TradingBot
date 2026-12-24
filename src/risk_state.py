"""Durable daily-risk and loss-streak state for the trading bot.

The daily loss anchor, the loss-streak counter and the BUY pause are hard risk
guardrails: audit point 4 requires that they survive a restart instead of being
rebuilt from scratch by a fresh process. This module owns the on-disk shape, the
atomic write and the fail-closed read, so :mod:`src.trading_bot` only has to map
its own attributes to :class:`RiskState`.

Reads never raise: a missing file yields a neutral state, an unreadable or
incompatible file yields ``RiskState(unreadable=True)`` and the caller must treat
that as "risk state unknown" (new entries blocked) rather than as "no risk
state". Writes raise so a live process can latch its kill switch instead of
trading with state it could not persist.
"""
from __future__ import annotations

import json
import logging
import math
import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

logger = logging.getLogger(__name__)

#: Schema version of the risk-state file; incompatible versions fail closed.
RISK_STATE_VERSION = 1
#: Timestamps are stored in UTC ISO-8601 with an explicit offset.
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S+00:00"


@dataclass
class RiskState:
    """Daily-risk and loss-streak bookkeeping that must outlive a restart."""

    anchor_date: date | None = None
    anchor_value: float = 0.0
    consecutive_losses: int = 0
    buy_pause_until_utc: datetime | None = None
    #: Timestamps of recent BUYs, used by the hourly BUY budget.
    buy_timestamps_utc: list[datetime] | None = None
    #: Last SELL per coin, used by the re-entry cooldown.
    last_sell_timestamps_utc: dict[str, datetime] | None = None
    #: True when the state file exists but cannot be trusted.
    unreadable: bool = False
    #: True when the state was loaded from disk instead of starting neutral.
    restored: bool = False
    #: When the store last wrote this snapshot, if it reported a timestamp.
    updated_utc: datetime | None = None
    #: Optimistic-concurrency counter of the store that produced the snapshot.
    #: The host-local file has no counter, so it stays 0 there.
    revision: int = 0
    #: Client order id of an order that was authorised but not yet resolved.
    #: While it is set, no new order may be authorised: an outcome the store
    #: has not confirmed must be reconciled by an operator, never overwritten.
    pending_client_order_id: str | None = None


def _parse_date(value: Any) -> date | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        # Backward-compatible: naive timestamps were always written as UTC.
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _finite_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def risk_state_to_payload(state: RiskState, *, now_utc: datetime | None = None) -> dict[str, Any]:
    """Serialises ``state`` into the on-disk JSON document."""
    now = now_utc or datetime.now(UTC)
    return {
        'version': RISK_STATE_VERSION,
        'updated_utc': now.strftime(TIMESTAMP_FORMAT),
        'daily_anchor_date': (
            state.anchor_date.isoformat() if state.anchor_date else None
        ),
        'daily_anchor_value': float(state.anchor_value),
        'consecutive_losses': int(state.consecutive_losses),
        'buy_pause_until_utc': (
            state.buy_pause_until_utc.astimezone(UTC).strftime(TIMESTAMP_FORMAT)
            if state.buy_pause_until_utc else None
        ),
        'buy_timestamps_utc': [
            timestamp.astimezone(UTC).strftime(TIMESTAMP_FORMAT)
            for timestamp in (state.buy_timestamps_utc or [])
        ],
        'last_sell_utc': {
            coin: timestamp.astimezone(UTC).strftime(TIMESTAMP_FORMAT)
            for coin, timestamp in (state.last_sell_timestamps_utc or {}).items()
        },
        'pending_client_order_id': state.pending_client_order_id,
    }


def _parse_anchor_value(payload: dict[str, Any]) -> float:
    anchor_raw = payload.get('daily_anchor_value', 0.0)
    anchor_value = _finite_float(anchor_raw) if anchor_raw is not None else 0.0
    if anchor_value is None or anchor_value < 0:
        raise ValueError("Risk state has an invalid daily anchor value")
    return anchor_value


def _parse_loss_streak(payload: dict[str, Any]) -> int:
    losses_raw = payload.get('consecutive_losses', 0)
    if isinstance(losses_raw, bool) or not isinstance(losses_raw, int):
        raise TypeError("Risk state has an invalid loss streak")
    if losses_raw < 0:
        raise ValueError("Risk state has a negative loss streak")
    return losses_raw


def _parse_buy_pause(payload: dict[str, Any]) -> datetime | None:
    pause_raw = payload.get('buy_pause_until_utc')
    pause_until = None
    if pause_raw is not None:
        pause_until = _parse_datetime(pause_raw)
        if pause_until is None:
            raise ValueError("Risk state has an invalid BUY pause timestamp")
    return pause_until


def _parse_anchor_date(payload: dict[str, Any]) -> date | None:
    anchor_raw_date = payload.get('daily_anchor_date')
    anchor_date = None
    if anchor_raw_date is not None:
        anchor_date = _parse_date(anchor_raw_date)
        if anchor_date is None:
            raise ValueError("Risk state has an invalid daily anchor date")
    return anchor_date


def _parse_buy_budget(payload: dict[str, Any]) -> list[datetime]:
    buys_raw = payload.get('buy_timestamps_utc') or []
    if not isinstance(buys_raw, list):
        raise TypeError("Risk state has an invalid BUY budget")
    buy_timestamps: list[datetime] = []
    for entry in buys_raw:
        parsed = _parse_datetime(entry)
        if parsed is None:
            raise ValueError("Risk state has an invalid BUY budget timestamp")
        buy_timestamps.append(parsed)
    return buy_timestamps


def _parse_reentry_cooldown(payload: dict[str, Any]) -> dict[str, datetime]:
    sells_raw = payload.get('last_sell_utc') or {}
    if not isinstance(sells_raw, dict):
        raise TypeError("Risk state has an invalid re-entry cooldown map")
    last_sell: dict[str, datetime] = {}
    for coin, entry in sells_raw.items():
        parsed = _parse_datetime(entry)
        if parsed is None or not isinstance(coin, str) or not coin:
            raise ValueError("Risk state has an invalid re-entry cooldown timestamp")
        last_sell[coin.upper()] = parsed
    return last_sell


def _parse_updated_utc(payload: dict[str, Any]) -> datetime | None:
    """Reads the snapshot timestamp, failing closed on a malformed one.

    A missing key stays valid: version-1 files written before the shared store
    existed carry no timestamp and the host-local backend does not need one. A
    present but unusable value is a defect, not an absent value - treating it as
    "recent enough" would let a broken store claim a fresh daily budget.
    """
    raw = payload.get('updated_utc')
    if raw is None:
        return None
    updated = _parse_datetime(raw)
    if updated is None:
        raise ValueError("Risk state has an invalid update timestamp")
    return updated


def _parse_pending_reservation(payload: dict[str, Any]) -> str | None:
    """Reads the unresolved order reservation, failing closed on a malformed one.

    The reservation is what makes an ambiguous order outcome visible to every
    node, so a value that cannot be used as a client order id is damage rather
    than "no reservation": dropping it silently would release a reservation
    whose order may still exist on the exchange.
    """
    raw = payload.get('pending_client_order_id')
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise ValueError("Risk state has an invalid pending order reservation")
    return raw.strip()


def parse_risk_state(payload: Any) -> RiskState:
    """Builds a :class:`RiskState` from a decoded JSON document.

    Raises :class:`TypeError` for a document with the wrong shape and
    :class:`ValueError` for a value that is not a trustworthy risk state, so a
    corrupt file can never silently reset the guardrails.

    Each guardrail is validated by its own reader, in the order the on-disk
    document lists them - version, daily anchor, loss streak, BUY pause, anchor
    date, BUY budget, re-entry cooldown, update timestamp, pending reservation -
    so a damaged file always reports its first defect instead of whichever check
    happens to run last.
    """
    if not isinstance(payload, dict):
        raise TypeError("Risk state document is not an object")
    version = payload.get('version')
    if version != RISK_STATE_VERSION:
        raise ValueError(f"Unsupported risk state version: {version!r}")

    anchor_value = _parse_anchor_value(payload)
    consecutive_losses = _parse_loss_streak(payload)
    buy_pause_until = _parse_buy_pause(payload)
    anchor_date = _parse_anchor_date(payload)
    buy_timestamps = _parse_buy_budget(payload)
    last_sell = _parse_reentry_cooldown(payload)
    updated_utc = _parse_updated_utc(payload)
    pending_client_order_id = _parse_pending_reservation(payload)

    return RiskState(
        anchor_date=anchor_date,
        anchor_value=anchor_value,
        consecutive_losses=consecutive_losses,
        buy_pause_until_utc=buy_pause_until,
        buy_timestamps_utc=buy_timestamps,
        last_sell_timestamps_utc=last_sell,
        updated_utc=updated_utc,
        pending_client_order_id=pending_client_order_id,
    )


def parse_risk_state_payload(payload: Any) -> tuple[RiskState, datetime | None]:
    """Returns the state together with the timestamp its document declares.

    A shared adapter must judge freshness from the store's own timestamp rather
    than from the local clock, so it needs that value apart from the state. It
    is returned here rather than parsed again by the caller, so there is only
    one validation path.
    """
    state = parse_risk_state(payload)
    return state, state.updated_utc

def read_risk_state(path: str | None, *, logger: logging.Logger = logger) -> RiskState:
    """Loads the risk state, failing closed on an unreadable file.

    A missing file is a legitimate neutral state (first run). Anything that
    exists but cannot be parsed, decoded or understood returns
    ``RiskState(unreadable=True)`` so the caller blocks new entries instead of
    starting the daily-loss budget and the loss streak from zero.
    """
    if not path:
        return RiskState()
    if not os.path.lexists(path):
        return RiskState()
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            payload = json.load(handle)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        logger.error(
            "Risk state at %s could not be read (%s); new entries stay blocked "
            "until it is repaired or removed by an operator.",
            path, exc,
        )
        return RiskState(unreadable=True)
    try:
        state = parse_risk_state(payload)
    except (ValueError, TypeError) as exc:
        logger.error(
            "Risk state at %s is invalid (%s); new entries stay blocked until "
            "it is repaired or removed by an operator.",
            path, exc,
        )
        return RiskState(unreadable=True)
    state.restored = True
    return state


def write_risk_state(
    state: RiskState,
    path: str | None,
    *,
    now_utc: datetime | None = None,
    logger: logging.Logger = logger,
) -> bool:
    """Atomically persists the risk state (temp file, fsync, ``os.replace``).

    Raises :class:`RuntimeError` on failure: risk state that cannot be written
    must stop a live process, not be dropped with a warning.
    """
    if not path:
        return False
    directory = os.path.dirname(os.path.abspath(path))
    temporary_path: str | None = None
    try:
        descriptor, temporary_path = tempfile.mkstemp(
            prefix='.risk-state-', suffix='.json', dir=directory)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
            json.dump(risk_state_to_payload(state, now_utc=now_utc), handle,
                      indent=2, ensure_ascii=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
        temporary_path = None
        directory_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        logger.debug("Risk state saved to %s", path)
        return True
    except (OSError, TypeError, ValueError) as exc:
        logger.error("Risk state could not be saved to %s: %s", path, exc)
        raise RuntimeError("Cannot persist risk state; stopping") from exc
    finally:
        if temporary_path is not None and os.path.exists(temporary_path):
            try:
                os.unlink(temporary_path)
            except OSError:
                pass


def risk_state_age_seconds(
    state: RiskState,
    *,
    now_utc: datetime | None = None,
) -> float | None:
    """Age of ``state`` in seconds, or ``None`` when its age is unknown.

    The shared store decides whether a risk snapshot is still trustworthy by its
    own age, and an unknown timestamp must never count as fresh: ``None`` is the
    caller's signal to block new entries, not to skip the freshness check.
    """
    if state.updated_utc is None:
        return None
    now = now_utc or datetime.now(UTC)
    return (now - state.updated_utc.astimezone(UTC)).total_seconds()


def apply_risk_snapshot(target: RiskState, source: RiskState) -> RiskState:
    """Copies the guardrail counters of ``source`` onto ``target`` in place.

    ``src.trading_bot`` keeps its own attributes as a mirrored view for existing
    consumers, and this is the single place that view is refreshed, so a shared
    snapshot cannot be applied partially by accident. The revision travels with
    the counters: a caller must never keep a stale compare-and-swap token after
    loading newer state.
    """
    target.anchor_date = source.anchor_date
    target.anchor_value = source.anchor_value
    target.consecutive_losses = source.consecutive_losses
    target.buy_pause_until_utc = source.buy_pause_until_utc
    target.buy_timestamps_utc = list(source.buy_timestamps_utc or [])
    target.last_sell_timestamps_utc = dict(source.last_sell_timestamps_utc or {})
    target.unreadable = source.unreadable
    target.updated_utc = source.updated_utc
    target.revision = source.revision
    target.pending_client_order_id = source.pending_client_order_id
    return target


def risk_state_revision_for_path(path: str) -> int:
    """Revision token of a host-local snapshot: its modification time.

    A file has no row counter, but a compare-and-swap still needs a token that
    changes when another writer replaces the file. ``st_mtime_ns`` is that token,
    and it is only ever compared to the value read together with the same file
    contents, never to a value from another host.
    """
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return 0


def write_risk_state_cas(
    state: RiskState,
    path: str | None,
    expected_revision: int,
    *,
    now_utc: datetime | None = None,
    logger: logging.Logger = logger,
) -> bool:
    """Atomically replaces the snapshot only if it still has ``expected_revision``.

    This is the host-local twin of the shared store's compare-and-swap: without
    it, two processes on one host could each read the same hourly BUY budget and
    both append, so the budget would be silently doubled. A mismatch returns
    ``False`` and writes nothing, which lets the caller re-read and retry.
    """
    if not path:
        return False
    current = risk_state_revision_for_path(path)
    if current != expected_revision:
        logger.warning(
            "Risk state at %s changed since it was read; refusing to overwrite "
            "the newer snapshot.",
            path,
        )
        return False
    write_risk_state(state, path, now_utc=now_utc, logger=logger)
    return True
