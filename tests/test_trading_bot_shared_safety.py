"""How ``src.trading_bot`` consumes the shared safety store (audit point 4).

The store is the authority for the daily-loss anchor and the hourly BUY budget
when shared safety is enabled, so these tests pin the bot-level contract: the
counters come from the store, a live process refuses to start against unusable
state, a host-local file is never consulted as a fallback, and a failed shared
write latches the shared switch instead of a file only one node can see. The
order path is covered too: the store reserves before the exchange sees the
order and only frees the reservation once the outcome is known.
"""
from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import ccxt
import pytest

from src.risk_state import RiskState
from src.shared_safety_config import SharedSafetySettings
from src.shared_safety_store import (
    KillSwitchSnapshot,
    SafetyStoreError,
    SafetyStoreSnapshot,
    SafetyStoreUnavailable,
    SharedSafetyCoordinator,
)
from src.trading_bot import BotConfig, CryptoTradingBot


class MemoryBackend:
    """In-memory stand-in for the shared store; no database is contacted."""

    def __init__(
        self,
        state: RiskState | None = None,
        *,
        updated_utc: datetime | None = None,
        read_error: Exception | None = None,
        write_error: Exception | None = None,
        activate_error: Exception | None = None,
    ) -> None:
        self.updated_utc = datetime.now(UTC) if updated_utc is None else updated_utc
        self.snapshot = SafetyStoreSnapshot(
            state=replace(state or RiskState(), restored=True),
            revision=1,
            updated_utc=self.updated_utc,
            pending_client_order_id=(state or RiskState()).pending_client_order_id,
        )
        self.kill = KillSwitchSnapshot(False, "", None, True)
        self._read_error = read_error
        self._write_error = write_error
        self._activate_error = activate_error
        self.writes = 0
        self.activations: list[str] = []

    def read_risk(self) -> SafetyStoreSnapshot:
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
        if self._write_error is not None:
            raise self._write_error
        assert expected_revision == self.snapshot.revision
        self.writes += 1
        written = replace(
            state,
            pending_client_order_id=pending_client_order_id,
            restored=True,
            revision=self.snapshot.revision + 1,
        )
        self.snapshot = SafetyStoreSnapshot(
            state=written,
            revision=written.revision,
            updated_utc=now_utc,
            pending_client_order_id=pending_client_order_id,
        )
        return self.snapshot

    def read_kill_switch(self) -> KillSwitchSnapshot:
        return self.kill

    def activate_kill_switch(self, reason: str, *, now_utc: datetime) -> None:
        if self._activate_error is not None:
            raise self._activate_error
        self.activations.append(reason)
        self.kill = KillSwitchSnapshot(True, reason, now_utc, True)


def _settings(tmp_path, *, max_age: int = 300, enabled: bool = True) -> SharedSafetySettings:
    return SharedSafetySettings(
        enabled=enabled,
        database_url="postgresql://user@db.example:5432/trading",
        account_id="acct-1",
        venue="kraken",
        mode="paper",
        schema="trading_safety",
        max_state_age_seconds=max_age,
        connect_timeout_seconds=5.0,
        cas_retries=3,
        health_file=f"{tmp_path}/shared_safety_status.env",
        risk_state_file=f"{tmp_path}/risk_state.json",
        kill_switch_file=f"{tmp_path}/kill_switch",
    )


def _shared_bot(monkeypatch, tmp_path, backend, *, dry_run: bool = True, **kwargs):
    """A bot whose safety coordinator talks to ``backend`` instead of a store."""
    monkeypatch.setenv("SIMULATE_DATA", "true")
    monkeypatch.setenv("DRY_RUN", "true" if dry_run else "false")
    monkeypatch.setenv("USE_TABULAR_MODEL", "false")
    monkeypatch.setenv("USE_ML_MODEL", "false")
    monkeypatch.setenv("PERFORMANCE_LOG_ENABLED", "false")
    monkeypatch.setenv("ANALYTICS_DB_ENABLED", "false")
    monkeypatch.setenv("TRADING_RISK_STATE_FILE", f"{tmp_path}/risk_state.json")
    monkeypatch.setenv("TRADING_KILL_SWITCH_FILE", f"{tmp_path}/kill_switch")
    if not dry_run:
        # ``src.bot_bootstrap`` refuses DRY_RUN=false without a fresh GO verdict,
        # so the live path needs the same evidence a deployment supplies.
        marker = tmp_path / "scorecard_status.env"
        marker.write_text(
            f"TIMESTAMP_UTC={datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
            "RUN_MODE=standard\nVERDICT=GO\nUNDERLYING_EXIT_CODE=0\nFINAL_EXIT_CODE=0\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("SCORECARD_STATUS_ENV", str(marker))
        monkeypatch.setenv("SCORECARD_STATUS_JSON", str(tmp_path / "absent.json"))
        monkeypatch.delenv("SIMULATION_INITIAL_BALANCE_FROM_KRAKEN", raising=False)

    settings = _settings(tmp_path, **kwargs)

    def build(config, *, dry_run=None, environ=None):
        return SharedSafetyCoordinator(
            backend, settings, environ={"DRY_RUN": "true" if dry_run else "false"})

    monkeypatch.setattr("src.trading_bot.build_shared_safety_coordinator", build)
    bot = CryptoTradingBot(BotConfig())
    bot.portfolio.save_state = lambda filepath=None: True
    return bot


def test_shared_counters_come_from_the_store_not_from_a_fresh_start(
    monkeypatch, tmp_path, caplog
):
    now = datetime.now(UTC)
    backend = MemoryBackend(RiskState(
        anchor_date=now.date(),
        anchor_value=250.0,
        consecutive_losses=2,
        buy_pause_until_utc=now + timedelta(minutes=30),
        buy_timestamps_utc=[now - timedelta(minutes=1)],
        last_sell_timestamps_utc={"BTC": now - timedelta(minutes=5)},
    ))

    with caplog.at_level(logging.INFO):
        bot = _shared_bot(monkeypatch, tmp_path, backend)

    assert bot.risk_state_unreadable is False
    assert bot.daily_anchor_date == now.date()
    assert bot.daily_anchor_value == pytest.approx(250.0)
    assert bot.consecutive_losses == 2
    assert len(bot.buy_timestamps_utc) == 1
    assert set(bot.last_sell_timestamps_utc) == {"BTC"}
    assert "Restored risk state" in caplog.text

    can_open, reason = bot._can_open_new_positions(250.0)
    assert can_open is False
    assert "BUY pause" in reason


def test_shared_mode_never_reads_the_host_local_risk_state_file(
    monkeypatch, tmp_path
):
    path = tmp_path / "risk_state.json"
    path.write_text(
        '{"version": 1, "daily_anchor_value": 1.0, "consecutive_losses": 9}',
        encoding="utf-8")
    backend = MemoryBackend(RiskState(
        anchor_date=datetime.now(UTC).date(), anchor_value=250.0))

    bot = _shared_bot(monkeypatch, tmp_path, backend)

    assert bot.daily_anchor_value == pytest.approx(250.0)
    assert bot.consecutive_losses == 0
    assert bot.risk_state_unreadable is False


def test_live_start_refuses_unusable_shared_state(monkeypatch, tmp_path, caplog):
    backend = MemoryBackend(
        read_error=SafetyStoreError("shared risk state row is missing"))

    with caplog.at_level(logging.CRITICAL), pytest.raises(
        RuntimeError, match="row is missing"
    ):
        _shared_bot(monkeypatch, tmp_path, backend, dry_run=False)

    assert "Refusing to start" in caplog.text


def test_live_start_refuses_stale_shared_state(monkeypatch, tmp_path, caplog):
    backend = MemoryBackend(updated_utc=datetime.now(UTC) - timedelta(hours=2))

    with caplog.at_level(logging.CRITICAL), pytest.raises(
        RuntimeError, match="older than"
    ):
        _shared_bot(monkeypatch, tmp_path, backend, dry_run=False)

    assert "Refusing to start" in caplog.text


def test_dry_run_may_start_against_stale_shared_state(monkeypatch, tmp_path):
    backend = MemoryBackend(
        RiskState(anchor_value=250.0),
        updated_utc=datetime.now(UTC) - timedelta(hours=2),
    )

    bot = _shared_bot(monkeypatch, tmp_path, backend)

    # Paper keeps running - it places no orders - but on the stored counters.
    assert bot.daily_anchor_value == pytest.approx(250.0)


def test_unreachable_store_blocks_new_entries(monkeypatch, tmp_path):
    backend = MemoryBackend(RiskState(anchor_value=250.0))
    bot = _shared_bot(monkeypatch, tmp_path, backend)
    backend._read_error = SafetyStoreUnavailable("connection refused")

    can_open, reason = bot._can_open_new_positions(250.0)

    assert can_open is False
    assert reason.startswith("Shared risk state unusable - ")
    assert bot.risk_state_unreadable is True


def test_buy_and_sell_counters_are_written_to_the_store(monkeypatch, tmp_path):
    backend = MemoryBackend()
    bot = _shared_bot(monkeypatch, tmp_path, backend)

    bot._register_buy_timestamp()
    bot._register_sell_timestamp("btc")

    stored = backend.snapshot.state
    assert len(stored.buy_timestamps_utc) == 1
    assert set(stored.last_sell_timestamps_utc) == {"BTC"}
    assert bot.buy_timestamps_utc == stored.buy_timestamps_utc
    assert not (tmp_path / "risk_state.json").exists()


def test_two_nodes_claim_one_daily_anchor(monkeypatch, tmp_path):
    backend = MemoryBackend()
    first = _shared_bot(monkeypatch, tmp_path, backend)
    second = _shared_bot(monkeypatch, tmp_path, backend)

    first._refresh_daily_anchor(300.0)
    second._refresh_daily_anchor(120.0)

    # The first writer wins and the other reloads it instead of overwriting it.
    assert first.daily_anchor_value == pytest.approx(300.0)
    assert second.daily_anchor_value == pytest.approx(300.0)
    assert backend.snapshot.state.anchor_value == pytest.approx(300.0)


def test_hourly_budget_spent_by_one_node_is_visible_to_the_other(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("MAX_BUYS_PER_HOUR", "1")
    backend = MemoryBackend()
    first = _shared_bot(monkeypatch, tmp_path, backend)
    second = _shared_bot(monkeypatch, tmp_path, backend)
    for bot in (first, second):
        bot.config.max_buys_per_hour = 1

    first._register_buy_timestamp()

    can_open, reason = second._can_open_new_positions(100.0)
    assert can_open is False
    assert "BUY-Limit" in reason


def test_failed_shared_write_latches_the_shared_switch(monkeypatch, tmp_path):
    backend = MemoryBackend(
        RiskState(anchor_value=250.0), write_error=RuntimeError("store unavailable"))
    bot = _shared_bot(monkeypatch, tmp_path, backend, dry_run=False)

    with pytest.raises(RuntimeError, match="store unavailable"):
        bot._persist_risk_state()

    assert bot.risk_state_unreadable is True
    assert backend.activations == ["risk state write failed"]
    # A cluster switch must not be latched by writing a file only one node sees.
    assert not (tmp_path / "kill_switch").exists()


def test_losing_close_persists_the_streak_but_not_the_shared_budget(
    monkeypatch, tmp_path
):
    now = datetime.now(UTC)
    backend = MemoryBackend(RiskState(
        anchor_date=now.date(),
        anchor_value=250.0,
        buy_timestamps_utc=[now - timedelta(minutes=1)],
    ))
    bot = _shared_bot(monkeypatch, tmp_path, backend)

    # A confirmed close only owns the loss streak and the BUY pause.
    bot.consecutive_losses = 3
    bot.buy_pause_until_utc = now + timedelta(minutes=10)
    bot._persist_risk_state()

    stored = backend.snapshot.state
    assert stored.consecutive_losses == 3
    assert stored.buy_pause_until_utc == now + timedelta(minutes=10)
    # The anchor and the hourly budget stay what the store says: a close on this
    # node may not roll back what another node committed.
    assert stored.anchor_value == pytest.approx(250.0)
    assert len(stored.buy_timestamps_utc) == 1
    assert bot.buy_timestamps_utc == stored.buy_timestamps_utc
    assert not (tmp_path / "risk_state.json").exists()


# --- order execution path -----------------------------------------------------
#
# ``src.execution_service`` owns the exchange call; the bot supplies the four
# shared-store callbacks. These tests pin the ordering that audit point 4 needs:
# the local gates run first, the store has the last word before the order goes
# out, and the reservation is only freed once the outcome is known.


class _LiveOrderStub:
    """Minimal ccxt stand-in that records every call the live path makes."""

    def __init__(
        self,
        trace: list[str] | None = None,
        *,
        network_error: Exception | None = None,
    ) -> None:
        self.calls: list[Any] = []
        self.trace = trace
        self._network_error = network_error

    def market(self, symbol: str) -> dict[str, Any]:
        self.calls.append(("market", symbol))
        return {"limits": {"amount": {"min": 0.0}}}

    def fetch_open_orders(self, symbol: str) -> list[Any]:
        self.calls.append(("open_orders", symbol))
        return []

    def fetch_closed_orders(self, symbol: str) -> list[Any]:
        self.calls.append(("closed_orders", symbol))
        return []

    def create_market_buy_order(self, symbol: str, amount: float,
                                params: Any = None) -> dict[str, Any]:
        self.calls.append(("buy", symbol, amount, params))
        if self.trace is not None:
            self.trace.append("submit")
        if self._network_error is not None:
            raise self._network_error
        return {
            "id": "o-1", "status": "closed", "amount": amount,
            "filled": amount, "average": 100.0, "cost": amount * 100.0,
        }


class _TracedBackend(MemoryBackend):
    """``MemoryBackend`` that appends its store transitions to a shared trace."""

    def __init__(self, state: RiskState | None = None, *,
                 trace: list[str] | None = None, **kwargs: Any) -> None:
        super().__init__(state, **kwargs)
        self.trace = trace

    def write_risk(self, state: RiskState, expected_revision: int,
                   **kwargs: Any) -> SafetyStoreSnapshot:
        pending_before = self.snapshot.pending_client_order_id
        snapshot = super().write_risk(state, expected_revision, **kwargs)
        if self.trace is not None:
            if snapshot.pending_client_order_id:
                self.trace.append("reserve")
            elif pending_before:
                self.trace.append("release")
        return snapshot

    def activate_kill_switch(self, reason: str, *, now_utc: datetime) -> None:
        if self.trace is not None:
            self.trace.append("latch")
        super().activate_kill_switch(reason, now_utc=now_utc)


class _SecondWriteFailsBackend(MemoryBackend):
    """Commits the reservation, then loses the connection on the completion."""

    def __init__(self, state: RiskState | None = None,
                 *, fail_after: int = 1) -> None:
        super().__init__(state)
        self._attempts = 0
        self._fail_after = fail_after

    def write_risk(self, state: RiskState, expected_revision: int,
                   **kwargs: Any) -> SafetyStoreSnapshot:
        self._attempts += 1
        if self._attempts > self._fail_after:
            raise SafetyStoreUnavailable("connection lost mid-trade")
        return super().write_risk(state, expected_revision, **kwargs)


def _live_bot(monkeypatch, tmp_path, backend, *, trace: list[str] | None = None,
              network_error: Exception | None = None, **kwargs):
    """A live shared-safety bot whose exchange is a recording stub."""
    bot = _shared_bot(monkeypatch, tmp_path, backend, dry_run=False, **kwargs)
    bot.exchange = _LiveOrderStub(trace, network_error=network_error)
    return bot


def test_store_reserves_before_the_exchange_sees_the_order(monkeypatch, tmp_path):
    trace: list[str] = []
    backend = _TracedBackend(RiskState(anchor_value=1000.0), trace=trace)
    bot = _live_bot(monkeypatch, tmp_path, backend, trace=trace)

    executed = bot._execute_real_trade(
        "BTC", "buy", 100.0, 50.0, portfolio_value=1000.0)

    assert executed is True
    # Reserve, submit, release - never submit first and hope the store agrees.
    assert trace == ["reserve", "submit", "release"]
    assert backend.snapshot.pending_client_order_id is None
    assert len(backend.snapshot.state.buy_timestamps_utc) == 1
    assert bot.performance["buys"] == 1


def test_store_denial_keeps_the_order_off_the_exchange(monkeypatch, tmp_path, caplog):
    backend = MemoryBackend(RiskState(
        anchor_value=1000.0,
        buy_pause_until_utc=datetime.now(UTC) + timedelta(minutes=30),
    ))
    bot = _live_bot(monkeypatch, tmp_path, backend)

    with caplog.at_level(logging.WARNING):
        executed = bot._execute_real_trade(
            "BTC", "buy", 100.0, 50.0, portfolio_value=1000.0)

    assert executed is False
    # The local gates ran first, the store refused afterwards, nothing was sent.
    assert bot.exchange.calls == [
        ("market", "BTC/EUR"), ("open_orders", "BTC/EUR")]
    assert backend.snapshot.pending_client_order_id is None
    assert not bot.portfolio.open_trades
    assert "Shared safety store blocked the buy order for BTC" in caplog.text
    assert "BUY pause" in caplog.text


def test_shared_reservation_blocks_a_second_order_in_the_same_process(
    monkeypatch, tmp_path
):
    backend = MemoryBackend(RiskState(anchor_value=1000.0))
    bot = _live_bot(monkeypatch, tmp_path, backend)

    first = bot._safety_pre_submit_order(
        action="buy", coin="BTC", client_order_id="cid-1", portfolio_value=1000.0)
    second = bot._safety_pre_submit_order(
        action="buy", coin="BTC", client_order_id="cid-2", portfolio_value=1000.0)

    assert first["allowed"] is True
    assert second["allowed"] is False
    assert "Unresolved order reservation cid-1" in second["reason"]


def test_ambiguous_submission_keeps_the_reservation_and_latches_the_store(
    monkeypatch, tmp_path
):
    trace: list[str] = []
    backend = _TracedBackend(RiskState(anchor_value=1000.0), trace=trace)
    bot = _live_bot(
        monkeypatch, tmp_path, backend, trace=trace,
        network_error=ccxt.NetworkError("submission timeout"))

    executed = bot._execute_real_trade(
        "BTC", "buy", 100.0, 50.0, portfolio_value=1000.0)

    assert executed is False
    assert trace == ["reserve", "submit", "latch"]
    # The order may exist on the exchange, so the reservation is never freed.
    assert backend.snapshot.pending_client_order_id
    assert len(backend.snapshot.state.buy_timestamps_utc) == 1
    # A cluster switch is latched in the store, not in a file one node can see.
    assert not (tmp_path / "kill_switch").exists()
    assert sum(1 for call in bot.exchange.calls if call[0] == "buy") == 1


def test_failed_completion_latches_the_store_and_keeps_the_fill(
    monkeypatch, tmp_path
):
    backend = _SecondWriteFailsBackend(RiskState(anchor_value=1000.0))
    bot = _live_bot(monkeypatch, tmp_path, backend)

    executed = bot._execute_real_trade(
        "BTC", "buy", 100.0, 50.0, portfolio_value=1000.0)

    assert executed is True
    assert "BTC" in bot.portfolio.open_trades
    assert bot.performance["buys"] == 1
    assert backend.activations == [
        "shared order completion failed: connection lost mid-trade"]
    assert not (tmp_path / "kill_switch").exists()
    # The fill stands, the reservation stays pending for reconciliation and the
    # latched switch stops the next order.
    assert backend.snapshot.pending_client_order_id
    decision = bot._safety_pre_submit_order(
        action="buy", coin="ETH", client_order_id="cid-2", portfolio_value=1000.0)
    assert decision["allowed"] is False
    assert "Kill switch active" in decision["reason"]


def test_disabled_store_never_gates_a_live_order(monkeypatch, tmp_path):
    backend = MemoryBackend()
    bot = _shared_bot(monkeypatch, tmp_path, backend, dry_run=False, enabled=False)
    bot.exchange = _LiveOrderStub()

    decision = bot._safety_pre_submit_order(
        action="buy", coin="BTC", client_order_id="cid-1", portfolio_value=1000.0)
    assert decision == {"allowed": True, "reason": "shared safety disabled"}

    executed = bot._execute_real_trade(
        "BTC", "buy", 100.0, 50.0, portfolio_value=1000.0)

    assert executed is True
    assert backend.snapshot.pending_client_order_id is None
