from __future__ import annotations

import logging
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from src.bot_runtime import (
    assert_live_scorecard_gate,
    publish_shared_safety_health,
    run_bot,
    run_fill_reconciliation,
)
from src.execution_owner import ExecutionOwnerLock
from src.fill_reconciliation import ReconciliationConfig, ReconciliationReport
from src.fill_reconciliation_history import (
    HISTORY_PATH_ENV,
    mismatch_streak,
    read_pass_history,
)
from src.scorecard_gate import scorecard_gate_settings
from src.trading_bot import CryptoTradingBot


class _AnalyticsWriter:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _Bot:
    def __init__(self, lock_path: str, config=None) -> None:
        self._execution_owner_lock = ExecutionOwnerLock(lock_path)
        self.analytics_writer = _AnalyticsWriter()
        self.config = config

    def _log_startup_banner(self) -> None:
        raise RuntimeError("stop runtime")

class _Config:
    def __init__(self, dry_run: bool) -> None:
        self.dry_run = dry_run


def _gate(tmp_path, verdict: str = "GO", *, seconds_ago: float = 60.0):
    marker = tmp_path / "latest_status.env"
    stamp = (datetime.now(UTC) - timedelta(seconds=seconds_ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    marker.write_text(
        f"TIMESTAMP_UTC={stamp}\nRUN_MODE=standard\nVERDICT={verdict}\n",
        encoding="utf-8",
    )
    return scorecard_gate_settings({
        "SCORECARD_STATUS_JSON": str(tmp_path / "absent.json"),
        "SCORECARD_STATUS_ENV": str(marker),
    })


def test_live_gate_accepts_fresh_go_before_the_loop(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "src.bot_runtime.scorecard_gate_settings", lambda: _gate(tmp_path))
    assert_live_scorecard_gate(_Bot("", _Config(False)), logging.getLogger("t"))


@pytest.mark.parametrize("verdict", ["HOLD", "NO-GO", "ERROR"])
def test_live_gate_refuses_live_loop_without_go(tmp_path, monkeypatch, verdict) -> None:
    monkeypatch.setattr(
        "src.bot_runtime.scorecard_gate_settings", lambda: _gate(tmp_path, verdict))
    with pytest.raises(ValueError, match=f"scorecard verdict is {verdict}"):
        assert_live_scorecard_gate(_Bot("", _Config(False)), logging.getLogger("t"))


def test_live_gate_is_silent_in_dry_run(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "src.bot_runtime.scorecard_gate_settings",
        lambda: pytest.fail("dry-run must not read the scorecard"),
    )
    assert_live_scorecard_gate(_Bot("", _Config(True)), logging.getLogger("t"))
    assert_live_scorecard_gate(_Bot("", None), logging.getLogger("t"))


def test_run_bot_refuses_live_loop_without_go(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "src.bot_runtime.scorecard_gate_settings",
        lambda: _gate(tmp_path, "NO-GO"),
    )
    bot = _Bot(str(tmp_path / "bot.lock"), _Config(False))

    with pytest.raises(ValueError, match="scorecard verdict is NO-GO"):
        run_bot(bot, logging.getLogger("test.bot_runtime"))

    # The loop never started (its stub raises RuntimeError), but the analytics
    # writer is still released and the execution lock was never taken.
    assert bot.analytics_writer.closed is True
    replacement = ExecutionOwnerLock(str(tmp_path / "bot.lock"))
    replacement.acquire()
    replacement.release()


def test_run_bot_releases_owner_lock_when_stopped(tmp_path):
    lock_path = str(tmp_path / "bot.lock")
    bot = _Bot(lock_path)

    with pytest.raises(RuntimeError, match="stop runtime"):
        run_bot(bot, logging.getLogger("test.bot_runtime"))

    assert bot.analytics_writer.closed is True
    replacement = ExecutionOwnerLock(lock_path)
    replacement.acquire()
    replacement.release()


def test_trading_bot_run_delegates_to_runtime(monkeypatch):
    calls = []
    monkeypatch.setattr("src.trading_bot._run_bot", lambda bot, logger: calls.append(bot))
    bot = CryptoTradingBot.__new__(CryptoTradingBot)

    bot.run()

    assert calls == [bot]


# ---------------------------------------------------------------------------
# Startup fill reconciliation
# ---------------------------------------------------------------------------


def _report(
    *,
    complete: bool = True,
    quantity: int = 0,
    fee: int = 0,
    checked_at: datetime | None = None,
) -> ReconciliationReport:
    return ReconciliationReport(
        complete=complete,
        reason="reconciled" if complete else "journal unreadable",
        checked_at=checked_at or datetime.now(UTC),
        lookback_days=30,
        base_currency="EUR",
        journal_rows=2,
        orders=2,
        counts={"matched": 2 - quantity, "unmatched": quantity},
        findings=[],
        quantity_mismatch=quantity,
        fee_mismatch=fee,
        exchange_calls=2,
        exchange_errors=0,
        journal_quantity_base=100.0,
        exchange_quantity_base=100.0 - quantity,
        journal_fee_base=1.0,
        exchange_fee_base=1.0,
    )


def _config(**overrides) -> ReconciliationConfig:
    values = {
        "enabled": True,
        "journal_file": "trade_journal.csv",
        "base_currency": "EUR",
        "exchange_name": "kraken",
        "lookback_days": 30,
        "read_limit": 4096,
        "page_limit": 100,
        "report_file": "",
        "api_key": "k",
        "api_secret": "s",
    }
    values.update(overrides)
    return ReconciliationConfig(**values)


def test_fill_reconciliation_skipped_in_dry_run(monkeypatch) -> None:
    monkeypatch.setattr(
        "src.bot_runtime.reconcile_and_report",
        lambda *args, **kwargs: pytest.fail("dry-run must not call the exchange"),
    )
    run_fill_reconciliation(_Bot("", _Config(True)), logging.getLogger("t"))
    run_fill_reconciliation(_Bot("", None), logging.getLogger("t"))


def test_fill_reconciliation_skipped_when_disabled(monkeypatch) -> None:
    monkeypatch.setattr(
        "src.bot_runtime.resolve_reconciliation_config", lambda: _config(enabled=False)
    )
    monkeypatch.setattr(
        "src.bot_runtime.reconcile_and_report",
        lambda *args, **kwargs: pytest.fail("disabled reconciliation must not run"),
    )
    run_fill_reconciliation(_Bot("", _Config(False)), logging.getLogger("t"))


def test_fill_reconciliation_reuses_bot_exchange_and_reports_mismatches(monkeypatch) -> None:
    seen = {}

    def fake_reconcile(settings, *, exchange=None, now=None, log=None):
        seen["settings"] = settings
        seen["exchange"] = exchange
        return _report(quantity=1)

    monkeypatch.setattr("src.bot_runtime.resolve_reconciliation_config", lambda: _config())
    monkeypatch.setattr("src.bot_runtime.reconcile_and_report", fake_reconcile)
    bot = _Bot("", _Config(False))
    bot.exchange = object()
    logger = logging.getLogger("test.fill_reconciliation")
    with pytest.MonkeyPatch.context() as patch:
        records = []
        patch.setattr(logger, "warning", lambda message, *args: records.append(message % args))
        run_fill_reconciliation(bot, logger)

    assert seen["exchange"] is bot.exchange
    assert seen["settings"].enabled is True
    assert any("do not match the exchange" in line for line in records)


def test_fill_reconciliation_never_raises(monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("unexpected bug")

    monkeypatch.setattr("src.bot_runtime.resolve_reconciliation_config", lambda: _config())
    monkeypatch.setattr("src.bot_runtime.reconcile_and_report", boom)
    run_fill_reconciliation(_Bot("", _Config(False)), logging.getLogger("t"))


def test_run_bot_reconciles_before_the_loop(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "src.bot_runtime.scorecard_gate_settings", lambda: _gate(tmp_path))
    monkeypatch.setattr("src.bot_runtime.resolve_reconciliation_config", lambda: _config())
    order = []
    monkeypatch.setattr(
        "src.bot_runtime.reconcile_and_report",
        lambda *args, **kwargs: order.append("reconcile") or _report(),
    )
    monkeypatch.setattr(
        "src.bot_runtime._run_loop", lambda bot, logger: order.append("loop")
    )
    bot = _Bot(str(tmp_path / "bot.lock"), _Config(False))

    run_bot(bot, logging.getLogger("test.bot_runtime"))

    assert order == ["reconcile", "loop"]


# ---------------------------------------------------------------------------
# Every startup pass belongs in the pass history, not only in the marker
# ---------------------------------------------------------------------------


def _history_path(tmp_path) -> str:
    """The history path the autouse conftest fixture configures for this test."""
    assert os.environ[HISTORY_PATH_ENV] == str(tmp_path / "pass_history.jsonl")
    return os.environ[HISTORY_PATH_ENV]


def test_startup_pass_is_recorded_in_the_history(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("src.bot_runtime.resolve_reconciliation_config", lambda: _config())
    monkeypatch.setattr(
        "src.bot_runtime.reconcile_and_report", lambda *a, **k: _report(quantity=1)
    )
    run_fill_reconciliation(_Bot("", _Config(False)), logging.getLogger("t"))

    records = read_pass_history(_history_path(tmp_path))
    assert len(records) == 1
    assert records[0]["complete"] is True
    assert records[0]["quantity_mismatch"] == 1
    assert records[0]["mismatches"] == 1
    assert mismatch_streak(_history_path(tmp_path)) == 1


def test_history_records_the_startup_pass_once_per_pass(tmp_path, monkeypatch) -> None:
    """Two startups in the same second must not count as a two-pass streak."""
    fixed_checked_at = datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr("src.bot_runtime.resolve_reconciliation_config", lambda: _config())
    monkeypatch.setattr(
        "src.bot_runtime.reconcile_and_report",
        lambda *a, **k: _report(quantity=1, checked_at=fixed_checked_at),
    )
    bot = _Bot("", _Config(False))
    run_fill_reconciliation(bot, logging.getLogger("t"))
    run_fill_reconciliation(bot, logging.getLogger("t"))

    assert len(read_pass_history(_history_path(tmp_path))) == 1


def test_incomplete_startup_pass_is_recorded_but_not_a_streak(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("src.bot_runtime.resolve_reconciliation_config", lambda: _config())
    monkeypatch.setattr(
        "src.bot_runtime.reconcile_and_report", lambda *a, **k: _report(complete=False)
    )
    run_fill_reconciliation(_Bot("", _Config(False)), logging.getLogger("t"))

    records = read_pass_history(_history_path(tmp_path))
    assert len(records) == 1
    assert records[0]["complete"] is False
    assert mismatch_streak(_history_path(tmp_path)) == 0


def test_reconciliation_failure_leaves_no_history_record(tmp_path, monkeypatch) -> None:
    """A pass that never produced a report must not appear in the timeline."""

    def boom(*args, **kwargs):
        raise RuntimeError("unexpected bug")

    monkeypatch.setattr("src.bot_runtime.resolve_reconciliation_config", lambda: _config())
    monkeypatch.setattr("src.bot_runtime.reconcile_and_report", boom)
    run_fill_reconciliation(_Bot("", _Config(False)), logging.getLogger("t"))

    assert read_pass_history(_history_path(tmp_path)) == []


def test_history_cannot_stop_the_bot(tmp_path, monkeypatch) -> None:
    """An unwritable history must not change what the startup path does."""
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv(HISTORY_PATH_ENV, str(blocked / "pass_history.jsonl"))
    monkeypatch.setattr("src.bot_runtime.resolve_reconciliation_config", lambda: _config())
    monkeypatch.setattr(
        "src.bot_runtime.reconcile_and_report", lambda *a, **k: _report(quantity=1)
    )
    logger = logging.getLogger("test.fill_reconciliation.history")
    lines = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(logger, "warning", lambda message, *args: lines.append(message % args))
        run_fill_reconciliation(_Bot("", _Config(False)), logger)

    assert any("do not match the exchange" in line for line in lines)


def test_skipped_reconciliation_writes_no_history(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "src.bot_runtime.reconcile_and_report",
        lambda *a, **k: pytest.fail("must not run"),
    )
    run_fill_reconciliation(_Bot("", _Config(True)), logging.getLogger("t"))
    monkeypatch.setattr(
        "src.bot_runtime.resolve_reconciliation_config", lambda: _config(enabled=False)
    )
    run_fill_reconciliation(_Bot("", _Config(False)), logging.getLogger("t"))

    assert read_pass_history(_history_path(tmp_path)) == []


def test_history_records_separate_startup_passes_in_different_seconds(tmp_path, monkeypatch) -> None:
    """A later reconciliation pass must remain distinct when it is in another second."""
    checked_times = iter((
        datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC),
        datetime(2026, 12, 13, 12, 0, 1, tzinfo=UTC),
    ))
    monkeypatch.setattr("src.bot_runtime.resolve_reconciliation_config", lambda: _config())
    monkeypatch.setattr(
        "src.bot_runtime.reconcile_and_report",
        lambda *a, **k: _report(quantity=1, checked_at=next(checked_times)),
    )

    bot = _Bot("", _Config(False))
    run_fill_reconciliation(bot, logging.getLogger("t"))
    run_fill_reconciliation(bot, logging.getLogger("t"))

    assert len(read_pass_history(_history_path(tmp_path))) == 2

def test_shared_safety_marker_is_published(tmp_path) -> None:
    from src.shared_safety_health import read_health_marker
    from src.shared_safety_store import SharedSafetyStatus

    marker = tmp_path / "shared_safety/latest_status.env"
    bot = _Bot(str(tmp_path / "bot.lock"), _Config(True))
    bot._safety = _SafetyStub(
        str(marker),
        SharedSafetyStatus(
            enabled=1, store_up=1, status_present=1, state_present=1,
            state_fresh=1, kill_switch_active=0, pending_order=0,
            checked_at=datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
            reason="shared state is fresh",
        ),
    )

    publish_shared_safety_health(bot, logging.getLogger("t"))

    health = read_health_marker(str(marker))
    assert health is not None
    assert (health.enabled, health.store_up, health.state_fresh) == (1, 1, 1)
    assert health.reason == "shared state is fresh"


def test_disabled_shared_safety_still_publishes_a_status(tmp_path) -> None:
    from src.shared_safety_health import read_health_marker
    from src.shared_safety_store import SharedSafetyStatus

    marker = tmp_path / "shared_safety/latest_status.env"
    bot = _Bot(str(tmp_path / "bot.lock"), _Config(True))
    bot._safety = _SafetyStub(
        str(marker),
        SharedSafetyStatus(
            enabled=0, store_up=0, status_present=0, state_present=0,
            state_fresh=0, kill_switch_active=0, pending_order=0,
            checked_at=datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
            reason="shared safety disabled",
        ),
    )

    publish_shared_safety_health(bot, logging.getLogger("t"))

    # A host without a shared store must be visible as disabled, not absent.
    health = read_health_marker(str(marker))
    assert health is not None
    assert health.enabled == 0


def test_a_bot_without_a_safety_store_publishes_nothing(tmp_path) -> None:
    bot = _Bot(str(tmp_path / "bot.lock"), _Config(True))

    publish_shared_safety_health(bot, logging.getLogger("t"))

    assert list(tmp_path.iterdir()) == []


def test_marker_write_failure_never_breaks_the_iteration(tmp_path, caplog) -> None:
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory", encoding="utf-8")
    bot = _Bot(str(tmp_path / "bot.lock"), _Config(True))
    bot._safety = _SafetyStub(
        str(blocker / "latest_status.env"),
        SimpleNamespace(
            enabled=1, store_up=1, status_present=1, state_present=1,
            state_fresh=1, kill_switch_active=0, pending_order=0,
            checked_at=datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
            reason="shared state is fresh",
        ),
    )

    with caplog.at_level(logging.WARNING):
        publish_shared_safety_health(bot, logging.getLogger("t"))

    assert "monitoring for the shared store is now stale" in caplog.text


class _SafetyStub:
    """The two coordinator attributes the publisher reads."""

    def __init__(self, health_file: str, status) -> None:
        self.settings = SimpleNamespace(health_file=health_file)
        self._status = status

    def status(self):
        return self._status


class _LoopBot(_Bot):
    """A bot that stops the loop right after the marker would be published."""

    def __init__(self, lock_path: str, config=None) -> None:
        super().__init__(lock_path, config)
        self.iteration = 0

    def _log_startup_banner(self) -> None:
        return None

    def _update_portfolio_balance(self) -> None:
        return None

    def _get_market_data(self):
        raise RuntimeError("stop the loop")


def test_loop_publishes_the_marker_before_trading_work(tmp_path) -> None:
    from src.bot_runtime import _run_loop
    from src.shared_safety_health import read_health_marker
    from src.shared_safety_store import SharedSafetyStatus

    marker = tmp_path / "results/shared_safety/latest_status.env"
    bot = _LoopBot(str(tmp_path / "bot.lock"), _Config(True))
    bot.config.simulation_initial_balance_from_kraken = False
    bot._safety = _SafetyStub(
        str(marker),
        SharedSafetyStatus(
            enabled=1, store_up=0, status_present=1, state_present=0,
            state_fresh=0, kill_switch_active=1, pending_order=0,
            checked_at=datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
            reason="shared store is unreachable",
        ),
    )

    with pytest.raises(RuntimeError, match="stop the loop"):
        _run_loop(bot, logging.getLogger("t"))

    health = read_health_marker(str(marker))
    assert health is not None
    assert (health.store_up, health.kill_switch_active) == (0, 1)
