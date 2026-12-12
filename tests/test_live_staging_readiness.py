from __future__ import annotations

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
