from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import src.live_staging_readiness as readiness


def test_live_configuration_requires_live_mode_credentials_and_clear_kill_switch(monkeypatch, tmp_path):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("EXCHANGE_NAME", "kraken")
    monkeypatch.setenv("KRAKEN_API_KEY", "key")
    monkeypatch.setenv("KRAKEN_API_SECRET", "secret")
    monkeypatch.setenv("TRADING_KILL_SWITCH_FILE", str(tmp_path / "kill-switch"))
    monkeypatch.setenv("TRADING_FILL_RECONCILIATION_ENABLED", "true")
    monkeypatch.setenv("SIMULATE_DATA", "false")
    monkeypatch.setenv("TRADING_RISK_STATE_FILE", str(tmp_path / "missing-risk-state.json"))

    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )

    checks = {check.name: check for check in readiness.check_configuration()}

    assert checks["live_mode_enabled"].passed is True
    assert checks["simulation_data_disabled"].passed is True
    assert checks["risk_state_readable"].passed is True
    assert checks["kraken_exchange"].passed is True
    assert checks["kraken_credentials"].passed is True
    assert checks["kill_switch_clear"].passed is True
    assert checks["fill_reconciliation_enabled"].passed is True


def test_live_configuration_fails_closed_when_kill_switch_exists(monkeypatch, tmp_path):
    kill_switch = tmp_path / "kill-switch"
    kill_switch.write_text("STOP", encoding="utf-8")
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("TRADING_KILL_SWITCH_FILE", str(kill_switch))
    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )

    checks = {check.name: check for check in readiness.check_configuration()}
    assert checks["kill_switch_clear"].passed is False


def test_scorecard_check_is_fail_closed(monkeypatch):
    monkeypatch.setattr(
        readiness,
        "scorecard_gate_settings",
        lambda: SimpleNamespace(evaluate=lambda: SimpleNamespace(
            allowed=False,
            reason="no scorecard",
            age_seconds=None,
        )),
    )

    check = readiness.check_scorecard()
    assert check.passed is False
    assert check.detail == "no scorecard"


def test_reconciliation_rejects_mismatches(monkeypatch):
    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )
    monkeypatch.setattr(
        readiness,
        "reconcile_journal_fills",
        lambda *_args, **_kwargs: SimpleNamespace(
            complete=True,
            has_mismatches=True,
            reason="reconciled",
            orders=3,
        ),
    )

    check = readiness.check_reconciliation(object())
    assert check.passed is False


def test_exchange_balance_requires_configured_base_currency(monkeypatch):
    class Exchange:
        def load_markets(self):
            return {"BTC/EUR": {}}

        def fetch_balance(self):
            return {"BTC": {"free": 0.1, "total": 0.1}}

        def fetch_open_orders(self):
            return []

    monkeypatch.setenv("BASE_CURRENCY", "EUR")
    checks = {check.name: check for check in readiness.check_exchange(Exchange())}

    assert checks["exchange_balance"].passed is False
    assert "EUR" in checks["exchange_balance"].detail


def test_exchange_checks_do_not_print_secrets(monkeypatch):
    class Exchange:
        def load_markets(self):
            return {"BTC/EUR": {}}

        def fetch_balance(self):
            return {"EUR": {"free": 10.0}}

        def fetch_open_orders(self):
            return []

    checks = readiness.check_exchange(Exchange())
    text = " ".join(check.detail for check in checks)
    assert "secret" not in text.lower()
    assert "key" not in text.lower()


def test_live_configuration_rejects_simulated_market_data(monkeypatch, tmp_path):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("SIMULATE_DATA", "true")
    monkeypatch.setenv("TRADING_RISK_STATE_FILE", str(tmp_path / "missing-risk-state.json"))
    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )

    checks = {check.name: check for check in readiness.check_configuration()}
    assert checks["simulation_data_disabled"].passed is False


def test_live_configuration_rejects_unwritable_risk_state(monkeypatch, tmp_path):
    risk_state = tmp_path / "risk-state.json"
    risk_state.write_text('{}', encoding="utf-8")
    monkeypatch.setenv("TRADING_RISK_STATE_FILE", str(risk_state))
    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )
    monkeypatch.setattr(readiness.os, "access", lambda *_args: False)

    checks = {check.name: check for check in readiness.check_configuration()}
    assert checks["risk_state_writable"].passed is False


def test_live_configuration_rejects_unreadable_risk_state(monkeypatch, tmp_path):
    risk_state = tmp_path / "risk-state.json"
    risk_state.write_text("{invalid", encoding="utf-8")
    monkeypatch.setenv("TRADING_RISK_STATE_FILE", str(risk_state))
    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )

    checks = {check.name: check for check in readiness.check_configuration()}
    assert checks["risk_state_readable"].passed is False


def test_fresh_state_is_recognized(monkeypatch, tmp_path):
    state_file = tmp_path / "state.json"
    state_file.write_text('{"last_recorded_fill_id": "abc123"}', encoding="utf-8")

    monkeypatch.setenv("TRADING_RISK_STATE_FILE", str(state_file))
    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )

    checks = {check.name: check for check in readiness.check_configuration()}
    assert checks["risk_state_age"].passed is True


def test_stale_state_is_detected(monkeypatch, tmp_path):
    state_file = tmp_path / "state.json"
    # State file with an old timestamp
    state_file.write_text(
        '{"last_recorded_fill_id": "abc123", "last_update": "2020-01-01T00:00:00Z"}',
        encoding="utf-8",
    )

    monkeypatch.setenv("TRADING_RISK_STATE_FILE", str(state_file))
    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )

    checks = {check.name: check for check in readiness.check_configuration()}
    assert checks["risk_state_age"].passed is False
    assert checks["risk_state_age"].detail == "Risk state is stale"


def test_missing_state_file_is_detected(monkeypatch, tmp_path):
    state_file = tmp_path / "missing-state.json"

    monkeypatch.setenv("TRADING_RISK_STATE_FILE", str(state_file))
    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )

    checks = {check.name: check for check in readiness.check_configuration()}
    assert checks["risk_state_file_exists"].passed is False
    assert checks["risk_state_file_exists"].detail == "Risk state file is missing"


def test_recorder_marker_is_respected(monkeypatch, tmp_path):
    state_file = tmp_path / "state.json"
    state_file.write_text('{"last_recorded_fill_id": "abc123"}', encoding="utf-8")

    monkeypatch.setenv("TRADING_RISK_STATE_FILE", str(state_file))
    monkeypatch.setenv("RECORDING_ENABLED", "true")
    monkeypatch.setattr(
        readiness,
        "resolve_reconciliation_config",
        lambda: SimpleNamespace(enabled=True),
    )

    checks = {check.name: check for check in readiness.check_configuration()}
    assert checks["recorder_marker"].passed is True


def test_market_data_requires_configuration(monkeypatch):
    monkeypatch.delenv("TRADING_MARKET_DATA_DIR", raising=False)

    checks = {check.name: check for check in readiness.check_market_data()}

    assert checks["market_data_configured"].passed is False
    assert checks["market_data_fresh"].passed is False


def test_market_data_rejects_stale_files(monkeypatch, tmp_path):
    (tmp_path / "tickers.csv").write_text(
        "observed_at_utc,symbol\n2026-12-13T10:00:00+00:00,ADA/EUR\n",
        encoding="utf-8",
    )
    (tmp_path / "candles_1m.csv").write_text(
        "timestamp_utc,symbol\n2026-12-13T10:00:00+00:00,ADA/EUR\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TRADING_MARKET_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TRADING_MARKET_DATA_MAX_AGE_SECONDS", "900")

    checks = {check.name: check for check in readiness.check_market_data(
        datetime(2026, 12, 13, 11, 0, tzinfo=UTC)
    )}

    assert checks["market_data_configured"].passed is True
    assert checks["market_data_fresh"].passed is False


def test_market_data_accepts_fresh_files(monkeypatch, tmp_path):
    (tmp_path / "tickers.csv").write_text(
        "observed_at_utc,symbol\n2026-12-13T10:59:30+00:00,ADA/EUR\n",
        encoding="utf-8",
    )
    (tmp_path / "candles_1m.csv").write_text(
        "timestamp_utc,symbol\n2026-12-13T10:59:00+00:00,ADA/EUR\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TRADING_MARKET_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TRADING_MARKET_DATA_MAX_AGE_SECONDS", "900")

    checks = {check.name: check for check in readiness.check_market_data(
        datetime(2026, 12, 13, 11, 0, tzinfo=UTC)
    )}

    assert checks["market_data_configured"].passed is True
    assert checks["market_data_fresh"].passed is True
