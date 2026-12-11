"""Tests for :mod:`src.exchange_bootstrap`."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import ccxt

from src.exchange_bootstrap import (
    ExchangeBootstrapContext,
    initialize_exchange,
    load_market_info,
)


@dataclass
class _Config:
    simulate_data: bool = False
    exchange_name: str = "kraken"
    api_key: str = ""
    api_secret: str = ""
    exchange_timeout_ms: int = 10_000
    simulation_initial_balance_from_kraken: bool = False
    base_currency: str = "EUR"
    quote_currencies: list[str] = field(default_factory=lambda: ["BTC", "ETH"])


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(f"{record.levelname}|{record.getMessage()}")


def _logger() -> logging.Logger:
    logger = logging.getLogger("test.exchange_bootstrap")
    logger.handlers.clear()
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    handler = _Records()
    logger.addHandler(handler)
    return logger


def _records(logger: logging.Logger) -> list[str]:
    handler = logger.handlers[0]
    assert isinstance(handler, _Records)
    return handler.records


def test_initialize_exchange_skips_live_connection_in_simulation(monkeypatch) -> None:
    logger = _logger()
    config = _Config(simulate_data=True)

    assert initialize_exchange(ExchangeBootstrapContext(config=config)) is None
    assert _records(logger) == []


def test_load_market_info_filters_quote_and_active_markets() -> None:
    logger = _logger()

    class _Exchange:
        def load_markets(self):
            return {
                "BTC/EUR": {"base": "BTC", "quote": "EUR", "active": True},
                "ETH/EUR": {"base": "ETH", "quote": "EUR", "active": True},
                "BTC/USD": {"base": "BTC", "quote": "USD", "active": True},
                "DOGE/EUR": {"base": "DOGE", "quote": "EUR", "active": False},
            }

    config = _Config()
    context = ExchangeBootstrapContext(
        config=config,
        exchange=_Exchange(),
        all_symbols=[],
        all_coins=[],
    )

    load_market_info(context)

    assert context.all_symbols == ["BTC/EUR", "ETH/EUR"]
    assert context.all_coins == ["BTC", "ETH"]


def test_load_market_info_falls_back_on_ccxt_error() -> None:
    logger = _logger()

    class _Exchange:
        def load_markets(self):
            raise ccxt.ExchangeError("boom")

    context = ExchangeBootstrapContext(
        config=_Config(),
        exchange=_Exchange(),
        all_symbols=[],
        all_coins=[],
    )

    load_market_info(context)

    assert context.all_symbols == ["BTC/EUR", "ETH/EUR"]
    assert context.all_coins == ["BTC", "ETH"]


def test_load_market_info_simulation_fallback_is_used_when_empty() -> None:
    logger = _logger()

    class _Exchange:
        def load_markets(self):
            return {}

    context = ExchangeBootstrapContext(
        config=_Config(simulate_data=True),
        exchange=_Exchange(),
        all_symbols=[],
        all_coins=[],
    )

    load_market_info(context)

    assert context.all_symbols == ["BTC/EUR", "ETH/EUR"]
    assert context.all_coins == ["BTC", "ETH"]
