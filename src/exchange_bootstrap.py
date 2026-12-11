"""Exchange construction and market discovery for the trading bot."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import ccxt

logger = logging.getLogger(__name__)


@dataclass
class ExchangeBootstrapContext:
    """Bot-owned configuration and market state used during startup."""

    config: Any
    exchange: Any = None
    all_symbols: list[str] | None = None
    all_coins: list[str] | None = None


def initialize_exchange(context: ExchangeBootstrapContext) -> Any:
    """Initialises the exchange with ccxt."""
    config = context.config
    if config.simulate_data:
        logger.info(
            "Simulation mode active, no real exchange connection.")
        return None
    try:
        exchange_class = getattr(ccxt, config.exchange_name)
        exchange = exchange_class({
            'apiKey': config.api_key,
            'secret': config.api_secret,
            'enableRateLimit': True,
            'timeout': config.exchange_timeout_ms,
            'options': {
                'adjustForTimeDifference': True,
                'verbose': False,
            },
        })
        logger.info(
            f"Exchange {config.exchange_name} successfully initialised.")
        return exchange
    except (ccxt.NetworkError, ccxt.ExchangeNotAvailable, ccxt.AuthenticationError) as e:
        if config.simulation_initial_balance_from_kraken:
            raise RuntimeError("Cannot initialize public Kraken exchange") from e
        logger.error(
            f"Exchange initialisation failed: {e}. Enabling simulation mode.")
        config.simulate_data = True
        return None
    except (ccxt.BaseError, AttributeError, TypeError, ValueError) as e:
        if config.simulation_initial_balance_from_kraken:
            raise RuntimeError("Cannot initialize public Kraken exchange") from e
        logger.error(
            f"Unexpected error during exchange initialisation: {e}. Enabling simulation mode.")
        config.simulate_data = True
        return None


def load_market_info(context: ExchangeBootstrapContext) -> None:
    """Loads all tradeable markets from the exchange."""
    config = context.config
    exchange = context.exchange
    all_symbols = context.all_symbols if context.all_symbols is not None else []
    all_coins = context.all_coins if context.all_coins is not None else []
    if exchange is None:
        context.all_symbols = all_symbols
        context.all_coins = all_coins
        return
    try:
        markets = exchange.load_markets()
        for symbol, market in markets.items():
            if market['quote'] == config.base_currency and market['active']:
                all_symbols.append(symbol)
                all_coins.append(market['base'])
        all_coins = sorted(set(all_coins))
        logger.info(
            f"Loaded {len(all_symbols)} trading pairs and {len(all_coins)} coins with {config.base_currency}.")
    except ccxt.BaseError as e:
        logger.error(f"Error loading market information: {e}")
        all_symbols = [
            f"{coin}/{config.base_currency}" for coin in config.quote_currencies]
        all_coins = config.quote_currencies
        logger.warning(
            "Using fallback coins for analysis due to an error loading market information.")
    if config.simulate_data:
        if not all_coins:
            all_coins = ['BTC', 'ETH']
        if not all_symbols:
            all_symbols = [
                f'{coin}/{config.base_currency}' for coin in all_coins]
    context.all_symbols = all_symbols
    context.all_coins = all_coins
