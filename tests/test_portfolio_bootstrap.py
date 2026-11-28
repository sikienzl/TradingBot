"""Unit tests for the portfolio bootstrap collaborator (layer 1).

Expectations are derived from the moved bodies in
``src/portfolio_bootstrap.py``: the dispatcher, the Kraken simulation
bootstrap, the simulated/offline seeding, the dry-run restore and the live
balance refresh.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import ccxt
import pytest

from src.portfolio import Portfolio
from src.portfolio_bootstrap import (
    PortfolioBootstrapContext,
    PortfolioBootstrapHooks,
    _apply_live_balances,
    _fetch_live_balances,
    _require_no_open_orders,
    _require_reconciled_live_state,
    currency_aliases,
    extract_cash_and_holdings,
    initialize_dry_run_portfolio,
    initialize_simulated_portfolio,
    initialize_simulation_portfolio_from_kraken,
    refresh_live_portfolio_balance,
    update_portfolio_balance,
)


class FakeExchange:
    def __init__(self, payload=None, error=None) -> None:
        self.payload = payload
        self.error = error
        self.calls: list[str] = []

    def fetch_balance(self):
        self.calls.append("fetch_balance")
        if self.error is not None:
            raise self.error
        return self.payload

    def fetch_open_orders(self):
        self.calls.append("fetch_open_orders")
        return []


def _config(**overrides):
    base = {
        "simulation_initial_balance_from_kraken": False,
        "simulate_data": True,
        "dry_run": False,
        "base_currency": "EUR",
        "api_key": "test-key",
        "api_secret": "test-secret",
        "exchange_timeout_ms": 5000,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _portfolio(tmp_path, base_currency="EUR"):
    portfolio = Portfolio(base_currency)
    portfolio.state_file = str(tmp_path / "portfolio.json")
    return portfolio


def _hooks(**overrides):
    base = {
        "public_paper_mode": lambda: False,
        "recover_paper_trade": lambda: None,
        "set_iteration": lambda value: None,
    }
    base.update(overrides)
    return PortfolioBootstrapHooks(**base)


def _context(config, portfolio, exchange=None):
    return PortfolioBootstrapContext(
        config=config, portfolio=portfolio, exchange=exchange)


# --- currency helpers ---------------------------------------------------------

def test_currency_aliases_base_and_prefixed_forms():
    assert currency_aliases("eur") == ["EUR", "ZEUR", "XEUR"]


def test_currency_aliases_btc_adds_exchange_symbols_without_duplicates():
    assert currency_aliases("BTC") == ["BTC", "ZBTC", "XBTC", "XBT", "XXBT"]


def test_extract_cash_and_holdings_prefers_first_present_alias():
    cash, holdings = extract_cash_and_holdings(
        {"ZEUR": 120.5, "XBT": 1.5, "BTC": 0.0, "LUNA": -2.0, "ADA": 4.0}, "EUR")
    assert cash == 120.5
    assert holdings == {"XBT": 1.5, "ADA": 4.0}


def test_extract_cash_and_holdings_btc_base_uses_xbt_alias():
    cash, holdings = extract_cash_and_holdings(
        {"XBT": 1.25, "EUR": 10.0, "ETH": 2.0}, "BTC")
    assert cash == 1.25
    assert holdings == {"EUR": 10.0, "ETH": 2.0}


def test_extract_cash_and_holdings_without_base_balance_keeps_cash_zero():
    cash, holdings = extract_cash_and_holdings({"ADA": 1.0}, "EUR")
    assert cash == 0.0
    assert holdings == {"ADA": 1.0}


# --- dispatcher ---------------------------------------------------------------

def test_update_portfolio_balance_dispatches_to_kraken_simulation(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "src.portfolio_bootstrap.initialize_simulation_portfolio_from_kraken",
        lambda context, hooks, *, log=None: calls.append("kraken"))
    context = _context(_config(simulation_initial_balance_from_kraken=True),
                       Portfolio("EUR"))
    update_portfolio_balance(context, _hooks())
    assert calls == ["kraken"]


def test_update_portfolio_balance_dispatches_to_simulated_without_exchange(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "src.portfolio_bootstrap.initialize_simulated_portfolio",
        lambda context, *, log=None: calls.append("simulated"))
    update_portfolio_balance(
        _context(_config(), Portfolio("EUR"), None), _hooks())
    assert calls == ["simulated"]


def test_update_portfolio_balance_dispatches_to_dry_run(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "src.portfolio_bootstrap.initialize_dry_run_portfolio",
        lambda context, *, log=None: calls.append("dry_run"))
    update_portfolio_balance(
        _context(_config(simulate_data=False, dry_run=True), Portfolio("EUR"),
                 FakeExchange()), _hooks())
    assert calls == ["dry_run"]


def test_update_portfolio_balance_dispatches_to_live_refresh(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "src.portfolio_bootstrap.refresh_live_portfolio_balance",
        lambda context, *, log=None: calls.append("live"))
    update_portfolio_balance(
        _context(_config(simulate_data=False), Portfolio("EUR"), FakeExchange()),
        _hooks())
    assert calls == ["live"]


# --- Kraken simulation bootstrap ---------------------------------------------

def test_kraken_bootstrap_skips_when_already_initialized(tmp_path, caplog):
    portfolio = _portfolio(tmp_path)
    portfolio.last_update = "seeded"
    exchange = FakeExchange({"free": {"EUR": 5}})
    with caplog.at_level(logging.INFO):
        initialize_simulation_portfolio_from_kraken(
            _context(_config(simulation_initial_balance_from_kraken=True),
                     portfolio, exchange), _hooks())
    assert portfolio.cash == 0.0
    assert exchange.calls == []
    assert caplog.records == []


def test_kraken_bootstrap_fetches_once_and_persists(tmp_path, monkeypatch, caplog):
    exchange = FakeExchange({"free": {"EUR": 19.25, "BTC": 3}})
    monkeypatch.setattr(ccxt, "kraken", lambda config: exchange)
    portfolio = _portfolio(tmp_path)
    portfolio.strict_persistence = True
    config = _config(simulation_initial_balance_from_kraken=True)
    with caplog.at_level(logging.INFO):
        initialize_simulation_portfolio_from_kraken(
            _context(config, portfolio, exchange), _hooks())
    assert portfolio.cash == 19.25
    assert portfolio.initial_portfolio_value == 19.25
    assert portfolio.last_update is not None
    assert exchange.calls == ["fetch_balance"]
    assert "Simulation initialized once from Kraken free EUR balance: 19.25 EUR" in caplog.text
    saved = json.loads((tmp_path / "portfolio.json").read_text())
    assert saved["cash"] == 19.25
    assert saved["base_currency"] == "EUR"


def test_kraken_bootstrap_requires_read_only_credentials(tmp_path, monkeypatch):
    def factory(config):  # pragma: no cover - must never run
        raise AssertionError("exchange client must not be created")

    monkeypatch.setattr(ccxt, "kraken", factory)
    portfolio = _portfolio(tmp_path)
    config = _config(simulation_initial_balance_from_kraken=True,
                     api_key="", api_secret="")
    with pytest.raises(RuntimeError,
                       match="Kraken read-only API credentials are required"):
        initialize_simulation_portfolio_from_kraken(
            _context(config, portfolio, None), _hooks())
    assert portfolio.last_update is None


def test_kraken_bootstrap_reuses_persisted_state_and_bumps_iteration(
        tmp_path, caplog):
    (tmp_path / "portfolio.json").write_text(json.dumps({
        "base_currency": "EUR", "cash": 11.5, "holdings": {},
        "open_trades": {}, "simulation_iteration": 42,
        "initial_portfolio_value": 19.25,
    }))
    portfolio = _portfolio(tmp_path)
    portfolio.strict_persistence = True
    exchange = FakeExchange({"free": {"EUR": 99}})
    iterations = []
    hooks = _hooks(set_iteration=iterations.append)
    with caplog.at_level(logging.WARNING):
        initialize_simulation_portfolio_from_kraken(
            _context(_config(simulation_initial_balance_from_kraken=True),
                     portfolio, exchange), hooks)
    assert portfolio.cash == 11.5
    assert iterations == [43]
    assert exchange.calls == []
    assert "Simulation restarted: restored the last saved portfolio" in caplog.text


def test_kraken_bootstrap_recovers_public_paper_trade_before_restore(tmp_path):
    (tmp_path / "portfolio.json").write_text(json.dumps({
        "base_currency": "EUR", "cash": 3.0, "holdings": {},
        "open_trades": {}, "simulation_iteration": 1,
    }))
    portfolio = _portfolio(tmp_path)
    portfolio.strict_persistence = True
    recovered = []
    hooks = _hooks(public_paper_mode=lambda: True,
                   recover_paper_trade=lambda: recovered.append(None))
    initialize_simulation_portfolio_from_kraken(
        _context(_config(simulation_initial_balance_from_kraken=True,
                         simulate_data=False), portfolio, None), hooks)
    assert recovered == [None]
    assert portfolio.cash == 3.0


def test_kraken_bootstrap_refuses_public_market_data_without_portfolio(tmp_path):
    portfolio = _portfolio(tmp_path)
    with pytest.raises(RuntimeError,
                       match="Initialize the paper portfolio separately"):
        initialize_simulation_portfolio_from_kraken(
            _context(_config(simulation_initial_balance_from_kraken=True,
                             simulate_data=False), portfolio, None), _hooks())


def test_kraken_bootstrap_fails_closed_on_corrupt_state(tmp_path, monkeypatch):
    (tmp_path / "portfolio.json").write_text("{")
    portfolio = _portfolio(tmp_path)
    portfolio.strict_persistence = True
    exchange = FakeExchange({"free": {"EUR": 5}})
    monkeypatch.setattr(ccxt, "kraken", lambda config: exchange)
    with pytest.raises(RuntimeError, match="Cannot restore simulation portfolio"):
        initialize_simulation_portfolio_from_kraken(
            _context(_config(simulation_initial_balance_from_kraken=True),
                     portfolio, exchange), _hooks())
    assert exchange.calls == []


def test_kraken_bootstrap_fails_closed_without_strict_persistence(tmp_path, monkeypatch):
    (tmp_path / "portfolio.json").write_text("{")
    portfolio = _portfolio(tmp_path)
    exchange = FakeExchange({"free": {"EUR": 5}})
    monkeypatch.setattr(ccxt, "kraken", lambda config: exchange)
    with pytest.raises(RuntimeError, match="Cannot restore existing simulation portfolio"):
        initialize_simulation_portfolio_from_kraken(
            _context(_config(simulation_initial_balance_from_kraken=True),
                     portfolio, exchange), _hooks())
    assert exchange.calls == []
    assert portfolio.last_update is None


def test_kraken_bootstrap_fails_closed_on_invalid_persisted_balances(tmp_path, monkeypatch):
    (tmp_path / "portfolio.json").write_text(json.dumps({
        "base_currency": "EUR", "cash": float("nan"), "holdings": {},
        "open_trades": {}, "simulation_iteration": 0,
    }))
    portfolio = _portfolio(tmp_path)
    portfolio.strict_persistence = True
    exchange = FakeExchange({"free": {"EUR": 5}})
    monkeypatch.setattr(ccxt, "kraken", lambda config: exchange)
    with pytest.raises(RuntimeError, match="Cannot restore simulation portfolio"):
        initialize_simulation_portfolio_from_kraken(
            _context(_config(simulation_initial_balance_from_kraken=True),
                     portfolio, exchange), _hooks())
    assert exchange.calls == []


@pytest.mark.parametrize("payload, message", [
    ({"free": {}}, "Could not obtain free EUR balance from Kraken"),
    ({"free": {"EUR": None}}, "Could not obtain free EUR balance from Kraken"),
    ({"free": {"EUR": "NaN"}}, "Kraken returned an invalid free EUR balance"),
    ({"free": {"EUR": -1}}, "Kraken returned an invalid free EUR balance"),
])
def test_kraken_bootstrap_rejects_invalid_balances(tmp_path, monkeypatch, caplog,
                                                   payload, message):
    exchange = FakeExchange(payload)
    monkeypatch.setattr(ccxt, "kraken", lambda config: exchange)
    portfolio = _portfolio(tmp_path)
    portfolio.strict_persistence = True
    with pytest.raises((RuntimeError, ValueError), match=message):
        initialize_simulation_portfolio_from_kraken(
            _context(_config(simulation_initial_balance_from_kraken=True),
                     portfolio, exchange), _hooks())
    assert portfolio.cash == 0.0
    assert portfolio.last_update is None
    assert not (tmp_path / "portfolio.json").exists()
    assert caplog.records == []


def test_kraken_bootstrap_maps_exchange_errors_to_runtime_error(tmp_path, monkeypatch):
    exchange = FakeExchange(error=ccxt.NetworkError("offline"))
    monkeypatch.setattr(ccxt, "kraken", lambda config: exchange)
    portfolio = _portfolio(tmp_path)
    with pytest.raises(RuntimeError, match="Could not obtain free EUR balance from Kraken"):
        initialize_simulation_portfolio_from_kraken(
            _context(_config(simulation_initial_balance_from_kraken=True),
                     portfolio, exchange), _hooks())
    assert not (tmp_path / "portfolio.json").exists()


def test_kraken_bootstrap_accepts_alias_and_zero_balance(tmp_path, monkeypatch):
    exchange = FakeExchange({"free": {"ZEUR": 0.0}})
    monkeypatch.setattr(ccxt, "kraken", lambda config: exchange)
    portfolio = _portfolio(tmp_path)
    initialize_simulation_portfolio_from_kraken(
        _context(_config(simulation_initial_balance_from_kraken=True),
                 portfolio, exchange), _hooks())
    assert portfolio.cash == 0.0
    assert portfolio.initial_portfolio_value == 0.0
    assert json.loads((tmp_path / "portfolio.json").read_text())["cash"] == 0


# --- simulated / offline seeding ---------------------------------------------

def test_simulated_seed_sets_default_capital(tmp_path, caplog):
    portfolio = _portfolio(tmp_path)
    with caplog.at_level(logging.INFO):
        initialize_simulated_portfolio(_context(_config(), portfolio), log=logging.getLogger())
    assert portfolio.cash == 1000.0
    assert portfolio.initial_portfolio_value == 1000.0
    assert portfolio.last_update is not None


def test_simulated_seed_logs_capital_in_base_currency(tmp_path, caplog):
    portfolio = _portfolio(tmp_path, "USD")
    with caplog.at_level(logging.INFO):
        initialize_simulated_portfolio(
            _context(_config(base_currency="USD"), portfolio))
    assert "Simulated starting capital: 1000.00 USD" in caplog.text


def test_simulated_seed_restores_persisted_state(tmp_path):
    (tmp_path / "portfolio.json").write_text(json.dumps({
        "base_currency": "EUR", "cash": 250.0, "holdings": {"BTC": 0.5},
        "open_trades": {}, "simulation_iteration": 3,
    }))
    portfolio = _portfolio(tmp_path)
    initialize_simulated_portfolio(_context(_config(), portfolio))
    assert portfolio.cash == 250.0
    assert portfolio.holdings == {"BTC": 0.5}
    assert portfolio.initial_portfolio_value is None


def test_simulated_seed_keeps_nonzero_cash_without_seeding(tmp_path):
    portfolio = _portfolio(tmp_path)
    portfolio.cash = 25.0
    initialize_simulated_portfolio(_context(_config(), portfolio))
    assert portfolio.cash == 25.0
    assert portfolio.initial_portfolio_value is None


def test_simulated_seed_keeps_existing_holdings(tmp_path):
    portfolio = _portfolio(tmp_path)
    portfolio.holdings["BTC"] = 1.0
    initialize_simulated_portfolio(_context(_config(), portfolio))
    assert portfolio.cash == 0.0
    assert portfolio.holdings == {"BTC": 1.0}


def test_simulated_seed_keeps_preinitialized_empty_portfolio(tmp_path):
    portfolio = _portfolio(tmp_path)
    portfolio.initial_portfolio_value = 0.0
    initialize_simulated_portfolio(_context(_config(), portfolio))
    assert portfolio.cash == 0.0
    assert portfolio.initial_portfolio_value == 0.0


def test_simulated_seed_runs_without_exchange(tmp_path, caplog):
    portfolio = _portfolio(tmp_path)
    initialize_simulated_portfolio(
        _context(_config(simulate_data=False), portfolio, None))
    assert portfolio.cash == 1000.0


# --- dry-run bootstrap --------------------------------------------------------

def test_dry_run_skips_when_already_initialized(tmp_path):
    portfolio = _portfolio(tmp_path)
    portfolio.last_update = "seeded"
    exchange = FakeExchange({"free": {"EUR": 5}})
    initialize_dry_run_portfolio(
        _context(_config(simulate_data=False, dry_run=True), portfolio, exchange))
    assert exchange.calls == []


def test_dry_run_restores_persisted_state(tmp_path):
    (tmp_path / "portfolio.json").write_text(json.dumps({
        "base_currency": "EUR", "cash": 7.5, "holdings": {},
        "open_trades": {}, "simulation_iteration": 0,
    }))
    portfolio = _portfolio(tmp_path)
    exchange = FakeExchange({"free": {"EUR": 99}})
    initialize_dry_run_portfolio(
        _context(_config(simulate_data=False, dry_run=True), portfolio, exchange))
    assert portfolio.cash == 7.5
    assert exchange.calls == []
    assert portfolio.last_update is not None


def test_dry_run_seeds_from_exchange(tmp_path, caplog):
    portfolio = _portfolio(tmp_path)
    exchange = FakeExchange({"free": {"EUR": 50.0, "BTC": 0.5, "LUNA": 0.0}})
    with caplog.at_level(logging.INFO):
        initialize_dry_run_portfolio(
            _context(_config(simulate_data=False, dry_run=True), portfolio, exchange))
    assert portfolio.cash == 50.0
    assert portfolio.holdings == {"BTC": 0.5}
    assert portfolio.initial_portfolio_value is None
    assert portfolio.last_update is not None
    assert "Portfolio initialized from exchange (dry-run mode)" in caplog.text


def test_dry_run_seeds_initial_value_when_no_holdings(tmp_path):
    portfolio = _portfolio(tmp_path)
    exchange = FakeExchange({"free": {"EUR": 42.0}})
    initialize_dry_run_portfolio(
        _context(_config(simulate_data=False, dry_run=True), portfolio, exchange))
    assert portfolio.initial_portfolio_value == 42.0


def test_dry_run_exchange_error_only_warns(tmp_path, caplog):
    portfolio = _portfolio(tmp_path)
    exchange = FakeExchange(error=ccxt.BaseError("boom"))
    with caplog.at_level(logging.WARNING):
        initialize_dry_run_portfolio(
            _context(_config(simulate_data=False, dry_run=True), portfolio, exchange))
    assert portfolio.cash == 0.0
    assert portfolio.last_update is None
    assert "Failed to load initial balance from exchange in dry-run mode: boom" in caplog.text


# --- live balance refresh -----------------------------------------------------

def test_live_refresh_updates_cash_and_holdings(tmp_path, caplog):
    portfolio = _portfolio(tmp_path)
    portfolio.cash = 120.5
    portfolio.holdings = {"XBT": 1.5, "ADA": 4.0}
    assert portfolio.save_state()
    exchange = FakeExchange({"free": {"ZEUR": 120.5, "XBT": 1.5, "ADA": 4.0}})
    with caplog.at_level(logging.INFO):
        refresh_live_portfolio_balance(
            _context(_config(simulate_data=False), portfolio, exchange))
    assert portfolio.cash == 120.5
    assert portfolio.holdings == {"XBT": 1.5, "ADA": 4.0}
    assert portfolio.last_update is not None
    assert "Portfolio balance updated" in caplog.text


def test_live_refresh_refuses_untracked_crypto_balances(tmp_path):
    portfolio = _portfolio(tmp_path)
    exchange = FakeExchange({"free": {"EUR": 120.5, "BTC": 0.1}})

    with pytest.raises(RuntimeError, match="no reconciled live portfolio state"):
        refresh_live_portfolio_balance(
            _context(_config(simulate_data=False), portfolio, exchange))


def test_live_refresh_refuses_persisted_balance_mismatch(tmp_path):
    portfolio = _portfolio(tmp_path)
    portfolio.cash = 100.0
    assert portfolio.save_state()
    exchange = FakeExchange({"free": {"EUR": 120.5}})

    with pytest.raises(RuntimeError, match="does not match Kraken balances"):
        refresh_live_portfolio_balance(
            _context(_config(simulate_data=False), portfolio, exchange))


def test_live_refresh_refuses_open_exchange_orders(tmp_path):
    portfolio = _portfolio(tmp_path)
    exchange = FakeExchange({"free": {"EUR": 120.5}})
    exchange.fetch_open_orders = lambda: [{"id": "unknown-order"}]

    with pytest.raises(RuntimeError, match="open or unrecognized orders"):
        refresh_live_portfolio_balance(
            _context(_config(simulate_data=False), portfolio, exchange))


@pytest.mark.parametrize("error", [
    ccxt.NetworkError("down"), ccxt.ExchangeError("rejected"),
    ccxt.BaseError("other")])
def test_live_refresh_fails_closed_without_touching_portfolio(tmp_path, error):
    portfolio = _portfolio(tmp_path)
    portfolio.cash = 33.0
    exchange = FakeExchange(error=error)
    with pytest.raises(RuntimeError, match="Cannot verify live Kraken balances"):
        refresh_live_portfolio_balance(
            _context(_config(simulate_data=False), portfolio, exchange))
    assert portfolio.cash == 33.0
    assert portfolio.last_update is None


@pytest.mark.parametrize("payload", [None, {"free": None}, {"free": {"EUR": float("nan")}}])
def test_live_refresh_rejects_malformed_or_non_finite_balances(tmp_path, payload):
    portfolio = _portfolio(tmp_path)
    exchange = FakeExchange(payload=payload)

    with pytest.raises(RuntimeError, match="invalid live balances"):
        refresh_live_portfolio_balance(
            _context(_config(simulate_data=False), portfolio, exchange))
    assert portfolio.last_update is None


# --- live balance refresh stages ---------------------------------------------
# These pin the behaviour of the four stage helpers that the live refresh is
# split into. They assert the ACTUAL contract of each stage in isolation: the
# RuntimeError wrapping of ccxt/AttributeError/TypeError/ValueError happens only
# in the orchestrator, so the stages themselves raise unwrapped.

def test_require_no_open_orders_accepts_empty_list(tmp_path):
    exchange = FakeExchange({"free": {"EUR": 1.0}})
    _require_no_open_orders(_context(_config(), _portfolio(tmp_path), exchange))
    assert exchange.calls == ["fetch_open_orders"]


def test_require_no_open_orders_without_capability(tmp_path):
    class NoOrdersExchange:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def fetch_balance(self):
            self.calls.append("fetch_balance")
            return {"free": {"EUR": 1.0}}

    exchange = NoOrdersExchange()
    with pytest.raises(RuntimeError, match="Cannot reconcile Kraken open orders") as info:
        _require_no_open_orders(_context(_config(), _portfolio(tmp_path), exchange))
    # Fail-closed contract: RuntimeError, not TypeError, and nothing chained.
    assert info.value.__cause__ is None
    assert exchange.calls == []


def test_require_no_open_orders_wraps_ccxt_error(tmp_path):
    class Boom(FakeExchange):
        def fetch_open_orders(self):
            self.calls.append("fetch_open_orders")
            raise ccxt.NetworkError("unreachable")

    with pytest.raises(RuntimeError, match="Cannot reconcile Kraken open orders") as info:
        _require_no_open_orders(_context(_config(), _portfolio(tmp_path), Boom()))
    assert isinstance(info.value.__cause__, ccxt.NetworkError)


@pytest.mark.parametrize("orders", [[{"id": "o1"}], {"not": "a list"}, "orders"])
def test_require_no_open_orders_refuses_unusable_order_lists(tmp_path, orders):
    exchange = FakeExchange({"free": {"EUR": 1.0}})
    exchange.fetch_open_orders = lambda: orders

    with pytest.raises(RuntimeError, match="open or unrecognized orders") as info:
        _require_no_open_orders(_context(_config(), _portfolio(tmp_path), exchange))
    assert info.value.__cause__ is None


def test_fetch_live_balances_returns_cash_and_holdings(tmp_path):
    exchange = FakeExchange({"free": {"ZEUR": 120.5, "XBT": 1.5, "ADA": 4.0}})
    assert _fetch_live_balances(
        _context(_config(simulate_data=False), _portfolio(tmp_path), exchange)
    ) == (120.5, {"XBT": 1.5, "ADA": 4.0})
    assert exchange.calls == ["fetch_balance"]


def test_fetch_live_balances_missing_free_key_is_empty(tmp_path):
    exchange = FakeExchange({"total": {"EUR": 5.0}})
    assert _fetch_live_balances(
        _context(_config(simulate_data=False), _portfolio(tmp_path), exchange)
    ) == (0.0, {})


def test_fetch_live_balances_rejects_non_dict_free_payload(tmp_path):
    exchange = FakeExchange({"free": "not-a-dict"})

    with pytest.raises(TypeError, match="invalid free-balance payload"):
        _fetch_live_balances(
            _context(_config(simulate_data=False), _portfolio(tmp_path), exchange))


@pytest.mark.parametrize("payload", [None, 7])
def test_fetch_live_balances_propagates_attribute_error(tmp_path, payload):
    exchange = FakeExchange(payload)

    with pytest.raises(AttributeError):
        _fetch_live_balances(
            _context(_config(simulate_data=False), _portfolio(tmp_path), exchange))


@pytest.mark.parametrize("payload", [
    {"free": {"EUR": float("nan")}},
    {"free": {"EUR": float("inf")}},
    {"free": {"EUR": -1.0}},
    {"free": {"EUR": 10.0, "BTC": float("nan")}},
    {"free": {"EUR": 10.0, "XBT": float("inf")}},
])
def test_fetch_live_balances_rejects_non_finite_or_negative(tmp_path, payload):
    exchange = FakeExchange(payload)

    with pytest.raises(ValueError, match="invalid live balances"):
        _fetch_live_balances(
            _context(_config(simulate_data=False), _portfolio(tmp_path), exchange))


def test_fetch_live_balances_ignores_non_positive_crypto_amounts(tmp_path):
    # extract_cash_and_holdings drops amounts <= 0 before the finite check, so a
    # negative crypto balance is not a rejection - pin that actual behaviour.
    exchange = FakeExchange({"free": {"EUR": 10.0, "BTC": -2.0, "ADA": 0.0}})

    assert _fetch_live_balances(
        _context(_config(simulate_data=False), _portfolio(tmp_path), exchange)
    ) == (10.0, {})


def test_require_reconciled_live_state_skips_when_not_initial():
    # No reconciliation window: foreign crypto balances are accepted.
    _require_reconciled_live_state(False, False, None, 120.5, {"BTC": 0.1})
    _require_reconciled_live_state(False, True, {"cash": 1.0}, 120.5, {"BTC": 0.1})


def test_require_reconciled_live_state_accepts_matching_snapshot():
    _require_reconciled_live_state(
        True, True, {"cash": 120.5, "XBT": 1.5}, 120.5, {"XBT": 1.5})


def test_require_reconciled_live_state_refuses_persisted_mismatch():
    with pytest.raises(RuntimeError, match="does not match Kraken balances"):
        _require_reconciled_live_state(
            True, True, {"cash": 100.0}, 120.5, {})


def test_require_reconciled_live_state_refuses_extra_currency_when_no_snapshot():
    with pytest.raises(RuntimeError, match="no reconciled live portfolio state"):
        _require_reconciled_live_state(True, False, None, 120.5, {"BTC": 0.1})


def test_require_reconciled_live_state_allows_cash_only_without_snapshot():
    _require_reconciled_live_state(True, False, None, 120.5, {})


def test_apply_live_balances_without_strict_persistence_does_not_save(tmp_path, caplog):
    portfolio = _portfolio(tmp_path)
    portfolio.strict_persistence = False
    saved = portfolio.save_state()
    assert saved
    state_before = Path(portfolio.state_file).read_text()

    with caplog.at_level(logging.INFO):
        _apply_live_balances(portfolio, _config(simulate_data=False),
                             120.5, {"XBT": 1.5})

    assert portfolio.cash == 120.5
    assert portfolio.holdings == {"XBT": 1.5}
    assert portfolio.last_update is not None
    assert Path(portfolio.state_file).read_text() == state_before
    assert ("Portfolio balance updated. Cash: 120.50 EUR, Holdings: {'XBT': 1.5}"
            in caplog.text)


def test_apply_live_balances_with_strict_persistence_saves(tmp_path):
    portfolio = _portfolio(tmp_path)
    portfolio.strict_persistence = True

    _apply_live_balances(portfolio, _config(simulate_data=False), 42.0, {})

    assert json.loads(Path(portfolio.state_file).read_text())["cash"] == 42.0


def test_live_refresh_checks_open_orders_before_fetching_balance(tmp_path):
    portfolio = _portfolio(tmp_path)
    exchange = FakeExchange({"free": {"EUR": 120.5}})

    refresh_live_portfolio_balance(
        _context(_config(simulate_data=False), portfolio, exchange))

    assert exchange.calls == ["fetch_open_orders", "fetch_balance"]
