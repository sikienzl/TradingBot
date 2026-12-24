"""Live order execution for the trading bot.

Layer-1 collaborator: the ccxt exchange is injected and every piece of
bot-owned state reaches the functions here as an explicit argument or callback,
so the fill-confirmation state machine and the real-money accounting can be
unit-tested against a stub exchange. :class:`CryptoTradingBot` keeps thin
delegators for every entry point here, and still owns the portfolio, the
journal, the performance counters and the cooldown bookkeeping.
"""
from __future__ import annotations

import logging
import math
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import ccxt

# Re-exported: the bot and the tests keep importing the entry API here.
from src.entry_candidate_loop import (
    EntryHooks,  # noqa: F401
    open_new_positions,  # noqa: F401
)
from src.execution_costs import (
    build_cost_estimate,
    execution_cost_journal_fields,
    fee_amount_in_quote,
    format_execution_cost_estimate,
    partial_fill_journal_fields,
)
from src.kill_switch import activate_kill_switch, kill_switch_active
from src.order_submission import submit_market_order

logger = logging.getLogger(__name__)

#: Order statuses after which the exchange will not change the fill again.
TERMINAL_ORDER_STATUSES = frozenset({
    "closed", "filled", "canceled", "cancelled", "expired", "rejected",
})


def order_fill_details(
    order: dict[str, Any],
    requested_amount: float,
    fallback_price: float,
) -> tuple[float, float, float]:
    """Returns validated filled amount, average price, and quote cost."""
    if not isinstance(order, dict):
        raise TypeError("Exchange order response is not an object.")
    status = str(order.get("status", "")).lower()
    filled_value = order.get("filled")
    if filled_value is None and status in {"closed", "filled"}:
        filled_value = order.get("amount", requested_amount)
    if filled_value is None:
        raise ValueError("Exchange order response does not report a filled amount.")

    filled = float(filled_value)
    average = float(order.get("average") or order.get("price") or fallback_price)
    cost = float(order.get("cost") or filled * average)
    if (
        not math.isfinite(filled)
        or not math.isfinite(average)
        or not math.isfinite(cost)
        or not math.isfinite(requested_amount)
        or not math.isfinite(fallback_price)
        or filled <= 0
        or average <= 0
        or cost <= 0
        or requested_amount <= 0
        or filled > requested_amount + max(1e-12, requested_amount * 1e-8)
    ):
        raise ValueError("Exchange order response contains invalid fill details.")
    return filled, average, cost


def _account_terminal_response(
    order: dict[str, Any],
    exchange: Any,
    requested_amount: float,
    fallback_price: float,
) -> tuple[str, Any, tuple[float, float, float, dict[str, Any]] | None]:
    """Classify the response and account an already terminal order.

    Returns ``(status, order_id, fill)``. ``fill`` is the accounted result of a
    terminal response; ``order_id`` is the handle a non-terminal response has to
    be refreshed with.
    """
    status = str(order.get("status", "")).lower()
    terminal_statuses = TERMINAL_ORDER_STATUSES
    if status in terminal_statuses:
        try:
            filled, average, cost = order_fill_details(
                order, requested_amount, fallback_price)
            return status, None, (filled, average, cost, order)
        except (TypeError, ValueError) as exc:
            order_id = order.get("id")
            if not order_id:
                raise ValueError(
                    "Terminal order response has no usable fill details or order ID."
                ) from exc
    else:
        order_id = order.get("id")
        if not order_id or exchange is None:
            raise ValueError(
                "Unconfirmed order response has no usable order ID."
            )
    return status, order_id, None


def _cancel_pending_order(
    exchange: Any,
    order_id: Any,
    symbol: str,
    status: str,
) -> Exception | None:
    """Best-effort cancel of a non-terminal order, returning the cancel error."""
    cancel_error = None
    if status not in TERMINAL_ORDER_STATUSES:
        try:
            exchange.cancel_order(order_id, symbol)
        except (ccxt.OrderNotFound, ccxt.InvalidOrder):
            pass
        except (ccxt.NetworkError, ccxt.ExchangeError) as exc:
            cancel_error = exc
    return cancel_error


def _refresh_until_terminal(
    exchange: Any,
    order_id: Any,
    symbol: str,
    cancel_error: Exception | None,
) -> dict[str, Any]:
    """Re-read the order and require a terminal status before accounting it."""
    try:
        refreshed_order = exchange.fetch_order(order_id, symbol)
    except (ccxt.NetworkError, ccxt.ExchangeError) as exc:
        raise ValueError(
            f"Could not refresh order {order_id} to confirm its final state."
        ) from exc

    if not isinstance(refreshed_order, dict):
        raise TypeError(f"Order {order_id} refresh returned an invalid response.")
    refreshed_status = str(refreshed_order.get("status", "")).lower()
    if refreshed_status not in TERMINAL_ORDER_STATUSES:
        error = ValueError(
            f"Order {order_id} remains non-terminal ({refreshed_status or 'unknown'}); "
            "fill state is not safe to account."
        )
        if cancel_error:
            raise error from cancel_error
        raise error
    return refreshed_order


def _confirmed_fill_with_fallback(
    refreshed_order: dict[str, Any],
    order: dict[str, Any],
    status: str,
    order_id: Any,
    requested_amount: float,
    fallback_price: float,
) -> tuple[float, float, float, dict[str, Any]]:
    """Account the refreshed order, falling back to the original terminal one."""
    try:
        filled, average, cost = order_fill_details(
            refreshed_order, requested_amount, fallback_price)
        return filled, average, cost, refreshed_order
    except (TypeError, ValueError) as exc:
        if status in TERMINAL_ORDER_STATUSES:
            try:
                filled, average, cost = order_fill_details(
                    order, requested_amount, fallback_price)
                return filled, average, cost, order
            except (TypeError, ValueError):
                pass
        else:
            raise ValueError(
                f"Order {order_id} has no usable confirmed fill details."
            ) from exc
        raise ValueError(
            f"Order {order_id} has no usable confirmed fill details."
        ) from exc


def confirm_order_fill_record(
    exchange: Any,
    order: dict[str, Any],
    symbol: str,
    requested_amount: float,
    fallback_price: float,
    *,
    logger: logging.Logger = logger,
) -> tuple[float, float, float, dict[str, Any]]:
    """Resolve an order response into a trustworthy ``(filled, average, cost)``.

    A non-terminal response is cancelled and re-read; only a terminal order is
    accounted, and a refresh that stays non-terminal raises rather than letting
    the portfolio guess at the fill.
    """
    if not isinstance(order, dict):
        raise TypeError("Exchange order response is not an object.")
    status, order_id, fill = _account_terminal_response(
        order, exchange, requested_amount, fallback_price)
    if fill is not None:
        return fill
    cancel_error = _cancel_pending_order(exchange, order_id, symbol, status)
    refreshed_order = _refresh_until_terminal(exchange, order_id, symbol, cancel_error)
    return _confirmed_fill_with_fallback(
        refreshed_order, order, status, order_id, requested_amount, fallback_price)


def confirm_order_fill(
    exchange: Any,
    order: dict[str, Any],
    symbol: str,
    requested_amount: float,
    fallback_price: float,
    *,
    logger: logging.Logger = logger,
) -> tuple[float, float, float]:
    """Resolve a confirmed fill while preserving the original three-value API."""
    filled, average, cost, _ = confirm_order_fill_record(
        exchange, order, symbol, requested_amount, fallback_price, logger=logger)
    return filled, average, cost


@dataclass(frozen=True)
class RealTradeHooks:
    """Bot-owned collaborators that :func:`execute_real_trade` needs.

    The bot passes these bound so the service never reaches into the bot, and
    monkeypatching a bot method in a test still takes effect.
    """

    confirm_fill: Callable[..., tuple[float, float, float]]
    record_close_performance: Callable[..., tuple[float, float, float]]
    trade_excursion_metrics: Callable[..., tuple[float, float]]
    append_trade_journal: Callable[[dict[str, Any]], Any]
    register_buy_timestamp: Callable[[], None]
    register_sell_timestamp: Callable[[str], None]
    update_portfolio_balance: Callable[[], None]
    confirm_fill_with_order: Callable[..., tuple[float, float, float, dict[str, Any]]] | None = None
    assert_execution_owner: Callable[[], None] | None = None
    # Shared safety store. ``pre_submit_order`` is the authoritative
    # authorisation immediately before the exchange call; the other three keep
    # the shared reservation consistent with the real order outcome. All four
    # are optional so a single-node bot keeps its local-only behaviour.
    pre_submit_order: Callable[..., dict[str, Any]] | None = None
    complete_order: Callable[[str], None] | None = None
    abort_known_rejection: Callable[[str], None] | None = None
    activate_effective_kill_switch: Callable[[str], None] | None = None


def _confirm_fill(
    hooks: RealTradeHooks,
    order: dict[str, Any],
    symbol: str,
    requested_amount: float,
    fallback_price: float,
) -> tuple[float, float, float, dict[str, Any]]:
    if hooks.confirm_fill_with_order is not None:
        return hooks.confirm_fill_with_order(
            order, symbol, requested_amount, fallback_price)
    filled, average, cost = hooks.confirm_fill(
        order, symbol, requested_amount, fallback_price)
    return filled, average, cost, order


def _require_trading_allowed(
    exchange: Any,
    config: Any,
    action: str,
    coin: str,
    logger: logging.Logger,
) -> bool:
    """Reject a live trade while the kill switch is latched or no exchange exists.

    Both guards log their own reason and keep the order off the exchange.
    """
    if kill_switch_active(config):
        logger.critical(
            "Trading kill switch is active at %s; refusing %s order for %s.",
            os.fspath(getattr(config, 'kill_switch_file', '.trading_kill_switch')),
            action,
            coin,
        )
        return False
    if exchange is None:
        logger.error(
            "Real trade cannot be executed in simulation mode or without an exchange.")
        return False
    return True


def _market_size_gate(
    exchange: Any,
    config: Any,
    coin: str,
    price: float,
    amount_in_base_currency: float,
    symbol: str,
    logger: logging.Logger,
) -> tuple[Any, bool]:
    """Resolve the market and check the order against the exchange minimum.

    Returns ``(market, ok)``; ``market`` is needed by the cost estimate later, so it
    is handed back even when the size check rejects the trade.
    """
    market = exchange.market(symbol)
    min_amount_base = market['limits']['amount']['min'] * \
        price if market['limits']['amount']['min'] else 0
    if amount_in_base_currency < min_amount_base and min_amount_base > 0:
        logger.warning(
            f"Trade amount {amount_in_base_currency:.2f} {config.base_currency} for {coin} is below the minimum of {min_amount_base:.2f} {config.base_currency}. Trade not executed.")
        return market, False
    return market, True


def _verify_open_orders_and_owner(
    exchange: Any,
    hooks: RealTradeHooks,
    symbol: str,
    logger: logging.Logger,
) -> bool:
    """Fail closed unless the symbol has no open order and this process owns it.

    An unreadable open-order list is treated like an existing order: the bot may not
    stack a second order on top of a state it cannot see.
    """
    try:
        open_orders = exchange.fetch_open_orders(symbol)
    except (AttributeError, ccxt.BaseError) as exc:
        logger.error(
            "Cannot verify open orders for %s; refusing execution: %s",
            symbol,
            exc,
        )
        return False
    if not isinstance(open_orders, list) or open_orders:
        logger.error(
            "Open or unrecognized orders exist for %s; refusing another order.",
            symbol,
        )
        return False
    if hooks.assert_execution_owner is not None:
        hooks.assert_execution_owner()
    return True


def _run_action_step(
    exchange: Any,
    config: Any,
    portfolio: Any,
    performance: dict[str, Any],
    hooks: RealTradeHooks,
    coin: str,
    action: str,
    price: float,
    amount_in_base_currency: float,
    symbol: str,
    market: Any,
    *,
    signal_source: str,
    signal_confidence: float | None,
    recommendation: str,
    reason: str,
    client_order_id: str | None,
    portfolio_value: float | None = None,
    logger: logging.Logger,
) -> bool:
    """Run the requested side and report whether the balance may be refreshed.

    An unknown ``action`` keeps the previous behaviour: neither side runs and the
    caller still refreshes the portfolio balance.
    """
    if action == "buy":
        bought = _execute_real_buy(
            exchange, config, portfolio, performance, hooks, coin, price,
            amount_in_base_currency, symbol,
            signal_source=signal_source,
            signal_confidence=signal_confidence,
            recommendation=recommendation,
            reason=reason,
            market_info=market,
            client_order_id=client_order_id,
            portfolio_value=portfolio_value,
            logger=logger,
        )
        if not bought:
            return False
    elif action == "sell":
        sold = _execute_real_sell(
            exchange, config, portfolio, performance, hooks, coin, price,
            amount_in_base_currency, symbol,
            signal_source=signal_source,
            recommendation=recommendation,
            reason=reason,
            market_info=market,
            client_order_id=client_order_id,
            portfolio_value=portfolio_value,
            logger=logger,
        )
        if not sold:
            return False
    return True


def execute_real_trade(
    exchange: Any,
    config: Any,
    portfolio: Any,
    performance: dict[str, Any],
    hooks: RealTradeHooks,
    coin: str,
    action: str,
    price: float,
    amount_in_base_currency: float,
    *,
    signal_source: str = 'rules',
    signal_confidence: float | None = None,
    recommendation: str = 'HOLD',
    reason: str = '',
    client_order_id: str | None = None,
    portfolio_value: float | None = None,
    logger: logging.Logger = logger,
) -> bool:
    """Live exchange trade execution (ccxt market orders).

    ``portfolio_value`` is only used by the shared pre-submit authorisation
    and stays optional for callers without a shared safety store.

    ``client_order_id`` is the idempotency key of this attempt. It is optional so
    an older caller keeps the previous behaviour, but without it an ambiguous
    submission cannot be recovered and only the kill-switch latch keeps the bot
    from trading on an unknown position.
    """
    if not _require_trading_allowed(exchange, config, action, coin, logger):
        return False

    symbol = f"{coin}/{config.base_currency}"
    try:
        market, market_ok = _market_size_gate(
            exchange, config, coin, price, amount_in_base_currency, symbol, logger)
        if not market_ok:
            return False

        if not _verify_open_orders_and_owner(exchange, hooks, symbol, logger):
            return False

        if not _run_action_step(
            exchange, config, portfolio, performance, hooks, coin, action, price,
            amount_in_base_currency, symbol, market,
            signal_source=signal_source,
            signal_confidence=signal_confidence,
            recommendation=recommendation,
            reason=reason,
            client_order_id=client_order_id,
            portfolio_value=portfolio_value,
            logger=logger,
        ):
            return False
        hooks.update_portfolio_balance()
        return True
    except ccxt.InsufficientFunds as e:
        logger.error(f"Insufficient funds for {action} {coin}: {e}")
        return False
    except ccxt.InvalidOrder as e:
        logger.error(
            f"Invalid order parameter for {action} {coin}: {e}")
        return False
    except (ccxt.NetworkError, ccxt.ExchangeError) as e:
        logger.error(
            f"Error executing trade ({action} {coin}): {e}")
        return False
    except ccxt.BaseError as e:
        logger.error(f"Exchange error executing trade ({action} {coin}): {e}")
        return False


def _authorize_submission(
    hooks: RealTradeHooks,
    *,
    action: str,
    coin: str,
    client_order_id: str | None,
    portfolio_value: float | None,
    logger: logging.Logger,
) -> bool:
    """Ask the shared safety store for the last word before the order.

    Without a shared store the local checks that already ran stay
    authoritative, so a single-node deployment keeps its behaviour. A DENY is
    never reinterpreted into an allow: the order simply is not submitted.
    """
    if hooks.pre_submit_order is None:
        return True
    decision = hooks.pre_submit_order(
        action=action,
        coin=coin,
        client_order_id=client_order_id,
        portfolio_value=portfolio_value,
    )
    if not decision.get("allowed"):
        logger.warning(
            "Shared safety store blocked the %s order for %s: %s",
            action,
            coin,
            decision.get("reason") or "no reason reported",
        )
        return False
    return True


def _latch_uncertain_order(
    hooks: RealTradeHooks,
    config: Any,
    reason: str,
    *,
    logger: logging.Logger,
) -> None:
    """Stop the bot through the kill switch that is effective for this host.

    With a shared store that is the shared switch, so a rejected or ambiguous
    order on one node also stops the other nodes.
    """
    if hooks.activate_effective_kill_switch is not None:
        hooks.activate_effective_kill_switch(reason)
        return
    activate_kill_switch(config, reason, logger)


def _complete_order(
    hooks: RealTradeHooks,
    client_order_id: str | None,
    *,
    logger: logging.Logger,
) -> None:
    """Release the shared reservation once the confirmed fill is accounted.

    A store error here must not undo a fill that really happened, so it is
    logged and the reservation stays pending for reconciliation.
    """
    if hooks.complete_order is None or not client_order_id:
        return
    try:
        hooks.complete_order(client_order_id)
    except Exception:  # the fill happened, never undo it
        logger.exception(
            "Shared safety store could not complete order %s; the "
            "reservation stays pending for reconciliation.",
            client_order_id,
        )


def _release_known_rejection(
    hooks: RealTradeHooks,
    order: dict[str, Any] | None,
    client_order_id: str | None,
    *,
    logger: logging.Logger,
) -> None:
    """Free the shared reservation when the exchange definitively rejected it.

    Only an explicitly terminal non-filling status counts; anything ambiguous
    keeps the reservation pending so the outcome has to be reconciled.
    """
    if hooks.abort_known_rejection is None or not client_order_id:
        return
    status = str((order or {}).get("status") or "").strip().lower()
    if status not in {"rejected", "canceled", "cancelled", "expired"}:
        return
    try:
        hooks.abort_known_rejection(client_order_id)
    except Exception:  # never mask the exchange outcome
        logger.exception(
            "Shared safety store could not release order %s after %s.",
            client_order_id,
            status,
        )


def _execute_real_buy(
    exchange: Any,
    config: Any,
    portfolio: Any,
    performance: dict[str, Any],
    hooks: RealTradeHooks,
    coin: str,
    price: float,
    amount_in_base_currency: float,
    symbol: str,
    *,
    signal_source: str,
    signal_confidence: float | None,
    recommendation: str,
    reason: str,
    market_info: Any = None,
    client_order_id: str | None = None,
    portfolio_value: float | None = None,
    logger: logging.Logger,
) -> bool:
    """Market buy, fill confirmation and the accounting that follows it.

    Returns ``False`` when the fill cannot be confirmed, which makes the caller
    stop before touching the balance.
    """
    requested_amount_coin = amount_in_base_currency / price
    estimate = build_cost_estimate(
        config, coin, price, amount_in_base_currency, market_info=market_info)
    logger.info(
        "Pre-trade BUY estimate for %s [client order id: %s]: %s",
        coin,
        client_order_id or 'none',
        format_execution_cost_estimate(estimate),
    )
    if not _authorize_submission(
        hooks, action="buy", coin=coin, client_order_id=client_order_id,
        portfolio_value=portfolio_value, logger=logger,
    ):
        return False
    try:
        order = submit_market_order(
            exchange, "buy", symbol, requested_amount_coin, client_order_id,
            logger=logger)
    except ccxt.NetworkError as exc:
        _latch_uncertain_order(
            hooks, config, f"BUY {coin}: {exc}", logger=logger)
        raise
    try:
        filled, average, cost, confirmed_order = _confirm_fill(
            hooks, order, symbol, requested_amount_coin, price
        )
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        _latch_uncertain_order(
            hooks, config, f"BUY {coin}: {exc}", logger=logger)
        _release_known_rejection(hooks, order, client_order_id, logger=logger)
        logger.error("Unable to confirm BUY fill for %s: %s", coin, exc)
        return False
    logger.info(
        f"✅ REAL TRADE (BUY): {filled:.4f} {coin} @ {average:.4f} {config.base_currency} (cost: {cost:.2f} {config.base_currency}, ID: {order.get('id', 'n/a')})")
    fee_base, exchange_fees = fee_amount_in_quote(
        confirmed_order, config.base_currency, coin, average)
    entry_cost = cost + fee_base if fee_base is not None else cost
    portfolio.add_trade(
        coin,
        average,
        filled,
        entry_cost,
        signal_source=signal_source,
        signal_confidence=signal_confidence,
        recommendation=recommendation,
    )
    portfolio.open_trades[coin]['entry_fee_known'] = fee_base is not None
    performance['buys'] += 1
    performance['by_source'][signal_source]['buys'] += 1
    hooks.register_buy_timestamp()
    _complete_order(hooks, client_order_id, logger=logger)
    hooks.append_trade_journal({
        'coin': coin,
        'action': 'buy',
        'price': average,
        'amount_coin': filled,
        'amount_base': entry_cost,
        'fee_base': fee_base if fee_base is not None else '',
        'exchange_fees': exchange_fees,
        'entry_cost_mode': 'live_exchange' if fee_base is not None else 'live_fee_unknown',
        'execution_cost_mode': 'live_exchange' if fee_base is not None else 'live_fee_unknown',
        'client_order_id': client_order_id or '',
        **partial_fill_journal_fields(requested_amount_coin, filled),
        **execution_cost_journal_fields(estimate),
        'signal_source': signal_source,
        'signal_confidence': signal_confidence,
        'recommendation': recommendation,
        'reason': reason,
        'dry_run': False,
    })
    return True


def _execute_real_sell(
    exchange: Any,
    config: Any,
    portfolio: Any,
    performance: dict[str, Any],
    hooks: RealTradeHooks,
    coin: str,
    price: float,
    amount_in_base_currency: float,
    symbol: str,
    *,
    signal_source: str,
    recommendation: str,
    reason: str,
    market_info: Any = None,
    client_order_id: str | None = None,
    portfolio_value: float | None = None,
    logger: logging.Logger,
) -> bool:
    """Market sell, fill confirmation and the accounting that follows it.

    Returns ``False`` when the portfolio cannot cover the sell, which makes the
    caller stop before touching the balance.
    """
    requested_amount_coin = amount_in_base_currency / price
    if coin not in portfolio.holdings or portfolio.holdings[coin] < requested_amount_coin:
        logger.warning(
            f"Insufficient {coin} ({portfolio.holdings.get(coin, 0):.4f}) in portfolio to sell {requested_amount_coin:.4f} {coin}.")
        return False
    estimate = build_cost_estimate(
        config, coin, price, amount_in_base_currency, market_info=market_info)
    logger.info(
        "Pre-trade SELL estimate for %s [client order id: %s]: %s",
        coin,
        client_order_id or 'none',
        format_execution_cost_estimate(estimate),
    )
    if not _authorize_submission(
        hooks, action="sell", coin=coin, client_order_id=client_order_id,
        portfolio_value=portfolio_value, logger=logger,
    ):
        return False
    try:
        order = submit_market_order(
            exchange, "sell", symbol, requested_amount_coin, client_order_id,
            logger=logger)
    except ccxt.NetworkError as exc:
        _latch_uncertain_order(
            hooks, config, f"SELL {coin}: {exc}", logger=logger)
        raise
    try:
        sold_amount_coin, average, cost, confirmed_order = _confirm_fill(
            hooks, order, symbol, requested_amount_coin, price
        )
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        _latch_uncertain_order(
            hooks, config, f"SELL {coin}: {exc}", logger=logger)
        _release_known_rejection(hooks, order, client_order_id, logger=logger)
        logger.error("Unable to confirm SELL fill for %s: %s", coin, exc)
        return False
    logger.info(
        f"✅ REAL TRADE (SELL): {sold_amount_coin:.4f} {coin} @ {average:.4f} {config.base_currency} (proceeds: {cost:.2f} {config.base_currency}, ID: {order.get('id', 'n/a')})")

    entry_trade = portfolio.open_trades.get(coin, {})
    fee_base, exchange_fees = fee_amount_in_quote(
        confirmed_order, config.base_currency, coin, average)
    entry_fee_known = entry_trade.get('entry_fee_known', False)
    original_amount_coin = float(
        entry_trade.get('amount_coin', requested_amount_coin))
    remaining_open_amount = max(
        0.0, original_amount_coin - sold_amount_coin)
    remaining_ratio = (
        remaining_open_amount / original_amount_coin
        if original_amount_coin > 0 else 0.0
    )
    gross_pnl_base = (average - float(entry_trade.get('buy_price', 0.0))) * sold_amount_coin
    net_accounting_known = fee_base is not None and entry_fee_known
    if net_accounting_known:
        pnl_base, pnl_pct, hold_seconds = hooks.record_close_performance(
            entry_trade, average, sold_amount_coin,
            net_proceeds=cost - (fee_base if fee_base is not None else 0.0),
        )
    else:
        pnl_base, pnl_pct, hold_seconds = hooks.record_close_performance(
            entry_trade, average, sold_amount_coin)
    mfe_pct, mae_pct = hooks.trade_excursion_metrics(entry_trade)
    hooks.append_trade_journal({
        'coin': coin,
        'action': 'sell',
        'price': average,
        'amount_coin': sold_amount_coin,
        'amount_base': cost,
        'pnl_base': pnl_base if net_accounting_known else '',
        'pnl_pct': pnl_pct if net_accounting_known else '',
        'gross_pnl_base': gross_pnl_base,
        'net_pnl_base': pnl_base if net_accounting_known else '',
        'fee_base': fee_base if fee_base is not None else '',
        'exchange_fees': exchange_fees,
        'execution_cost_mode': 'live_exchange' if net_accounting_known else 'live_fee_unknown',
        'client_order_id': client_order_id or '',
        'hold_seconds': hold_seconds,
        'mfe_pct': mfe_pct,
        'mae_pct': mae_pct,
        **partial_fill_journal_fields(requested_amount_coin, sold_amount_coin),
        **execution_cost_journal_fields(estimate),
        'signal_source': entry_trade.get('signal_source', 'rules'),
        'signal_confidence': entry_trade.get('signal_confidence', ''),
        'recommendation': entry_trade.get('recommendation', ''),
        'reason': reason,
        'dry_run': False,
    })
    hooks.register_sell_timestamp(coin)
    _complete_order(hooks, client_order_id, logger=logger)
    if remaining_open_amount > 1e-12 and coin in portfolio.open_trades:
        portfolio.open_trades[coin]['amount_coin'] = remaining_open_amount
        portfolio.open_trades[coin]['amount_base'] = float(
            entry_trade.get('amount_base', 0.0)) * remaining_ratio
    else:
        portfolio.remove_trade(coin)
    return True
