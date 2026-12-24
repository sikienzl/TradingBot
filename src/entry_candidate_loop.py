"""Entry candidate loop: shortlist -> entry gates -> one executed buy each.

Layer-1 collaborator extracted from :mod:`src.execution_service` so the entry
loop can grow its own safety checkpoints without growing the live execution
state machine. The ccxt exchange is never touched here: every piece of
bot-owned state reaches these functions as an explicit argument or through
:class:`EntryHooks`, so the candidate loop is unit-tested against stubs.

The risk gates, position sizing, momentum filter, cooldown bookkeeping and the
news veto stay with the bot; this module only drives the candidate loop and
reports why a shortlisted candidate did not become a position.
"""
from __future__ import annotations

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from src.execution_costs import (
    build_cost_estimate,
    execution_cost_block_reason,
    format_execution_cost_estimate,
    quote_from_record,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EntryHooks:
    """Bot-owned collaborators that :func:`open_new_positions` needs.

    The risk gates, position sizing, momentum filter and cooldown bookkeeping
    stay with the bot; the service only drives the candidate loop.
    """

    get_atr: Callable[..., float]
    compute_position_size: Callable[..., float]
    passes_momentum_filter: Callable[[dict[str, Any]], tuple[bool, str]]
    resolve_cooldown_seconds: Callable[[float, float], tuple[int, str]]
    in_reentry_cooldown: Callable[..., tuple[bool, int]]
    execute_trade: Callable[..., bool]
    log_blocked_attempts: Callable[[list[dict[str, Any]]], None]
    news_veto: Callable[[str, dict[str, Any]], tuple[bool, str]] | None = None


def open_new_positions(
    config: Any,
    portfolio: Any,
    hooks: EntryHooks,
    current_market_data: dict[str, Any],
    market_analysis: dict[str, Any],
    top_buy_recommendations: list[str],
    portfolio_value_live: float,
    *,
    effective_trade_amount: float,
    effective_max_open_trades: int,
    can_open_positions: bool,
    block_reason: str,
    logger: logging.Logger = logger,
) -> None:
    """Open new positions for the selected buy candidates within risk limits."""
    # Step 5: Trade logic - open new positions
    current_open_trades_count = len(portfolio.open_trades)
    available_funds_for_trade = portfolio.cash
    min_required_cash = config.min_trade_amount if config.allow_partial_trades else effective_trade_amount

    if not can_open_positions:
        logger.warning(
            f"⛔ Risk guardrail blocking new positions: {block_reason}")
    elif available_funds_for_trade >= min_required_cash and current_open_trades_count < effective_max_open_trades:
        logger.info(
            f"Attempting to open new positions. Available: {available_funds_for_trade:.2f} {config.base_currency}, Open trades: {current_open_trades_count}/{effective_max_open_trades}, Min amount: {min_required_cash:.2f} {config.base_currency}, Effective trade amount: {effective_trade_amount:.2f} {config.base_currency}.")
        _open_candidate_positions(
            config, portfolio, hooks, current_market_data, market_analysis,
            top_buy_recommendations, portfolio_value_live,
            effective_trade_amount, effective_max_open_trades,
            logger=logger,
        )
    elif current_open_trades_count >= effective_max_open_trades:
        logger.info(
            f"Maximum number of open trades ({effective_max_open_trades}) reached. No new buys.")
    else:
        logger.info(
            f"Insufficient available funds ({available_funds_for_trade:.2f} {config.base_currency}) for minimum trade ({min_required_cash:.2f} {config.base_currency}).")


def _open_candidate_positions(
    config: Any,
    portfolio: Any,
    hooks: EntryHooks,
    current_market_data: dict[str, Any],
    market_analysis: dict[str, Any],
    top_buy_recommendations: list[str],
    portfolio_value_live: float,
    effective_trade_amount: float,
    effective_max_open_trades: int,
    *,
    logger: logging.Logger,
) -> None:
    """Walk the shortlist and buy every candidate that clears the entry gates."""
    blocked_buy_attempts: list[dict[str, Any]] = []
    successful_buy_count = 0
    for coin in top_buy_recommendations:
        # Only trade if no position is already open
        if coin not in portfolio.open_trades and coin not in portfolio.holdings:
            coin_data = market_analysis.get(coin, {})
            attempt_meta = {
                'coin': coin,
                'signal_source': coin_data.get('signal_source', 'rules'),
                'score': coin_data.get('score', 0),
                'recommendation': coin_data.get('recommendation', 'HOLD'),
                'position_size_text': 'n/a',
                'cash_text': f"{portfolio.cash:.2f}",
                'cooldown_text': 'n/a',
            }
            price_data = current_market_data.get(coin)
            if price_data:
                current_price = price_data['price']
                atr = hooks.get_atr(coin, period=14)
                position_size = hooks.compute_position_size(
                    coin, current_price, atr,
                    portfolio_value_live, effective_trade_amount,
                    attempt_meta)

                if position_size < config.min_trade_amount:
                    logger.info(
                        f"Skipping {coin}: effective trade amount {position_size:.2f} {config.base_currency} is below MIN_TRADE_AMOUNT {config.min_trade_amount:.2f}.")
                    blocked_buy_attempts.append({
                        **attempt_meta,
                        'reason': (
                            'below_min_trade_amount '
                            f'({position_size:.2f} < {config.min_trade_amount:.2f})'
                        ),
                    })
                    continue

                if portfolio.cash >= position_size:
                    blocked = _attempt_candidate_buy(
                        config, portfolio, hooks, coin, coin_data, attempt_meta,
                        current_price, atr, position_size,
                        portfolio_value=portfolio_value_live,
                        logger=logger,
                    )
                    if blocked is None:
                        successful_buy_count += 1
                        # Update available capital
                        if len(portfolio.open_trades) >= effective_max_open_trades:
                            logger.info(
                                "Maximum number of open trades reached, stopping further buys.")
                            break
                    else:
                        blocked_buy_attempts.append(blocked)
                else:
                    logger.warning(
                        f"Insufficient available funds ({portfolio.cash:.2f} {config.base_currency}) for a trade of {position_size:.2f} {config.base_currency} for {coin}.")
                    blocked_buy_attempts.append({
                        **attempt_meta,
                        'reason': (
                            'insufficient_available_funds '
                            f'({portfolio.cash:.2f} < {position_size:.2f})'
                        ),
                    })
            else:
                logger.warning(
                    f"Price data for {coin} not found, cannot buy.")
                blocked_buy_attempts.append({
                    **attempt_meta,
                    'reason': 'missing_price_data',
                })
        else:
            logger.debug(
                f"{coin} already in portfolio or open position.")
    if top_buy_recommendations and successful_buy_count == 0:
        hooks.log_blocked_attempts(blocked_buy_attempts)


def _attempt_candidate_buy(
    config: Any,
    portfolio: Any,
    hooks: EntryHooks,
    coin: str,
    coin_data: dict[str, Any],
    attempt_meta: dict[str, Any],
    current_price: float,
    atr: float,
    position_size: float,
    *,
    portfolio_value: float | None = None,
    logger: logging.Logger,
) -> dict[str, Any] | None:
    """Run the momentum/cooldown gates and execute one candidate buy.

    Returns ``None`` when the position was opened, otherwise the blocked-attempt
    record that the caller adds to its diagnostics list. ``portfolio_value`` is
    handed to the execution layer because the shared pre-submit authorisation
    needs the daily-loss budget it is measured against.
    """
    logger.info(
        f"ℹ️ Attempting to buy {coin}...")
    signal_source = coin_data.get(
        'signal_source', 'rules')
    signal_confidence = coin_data.get(
        'signal_confidence')
    passes_filter, filter_reason = hooks.passes_momentum_filter(
        coin_data)
    if not passes_filter:
        logger.info(
            f"⛔ Momentum filter blocked entry for {coin}: {filter_reason}")
        return {**attempt_meta, 'reason': filter_reason}
    effective_cooldown, cooldown_mode = hooks.resolve_cooldown_seconds(
        current_price, atr)
    in_cooldown, cooldown_remaining = hooks.in_reentry_cooldown(
        coin, cooldown_seconds=effective_cooldown)
    if in_cooldown:
        cooldown_text = (
            f"{cooldown_remaining}s remaining "
            f"(effective={effective_cooldown}s, {cooldown_mode})"
        )
        logger.info(
            f"⛔ Re-entry cooldown active for {coin}: {cooldown_remaining}s remaining "
            f"(effective={effective_cooldown}s, base={config.reentry_cooldown_seconds}s, {cooldown_mode})")
        return {
            **attempt_meta,
            'reason': 'reentry_cooldown_active',
            'cooldown_text': cooldown_text,
        }
    max_spread_bps = float(getattr(config, 'max_entry_spread_bps', 0.0))
    if max_spread_bps > 0:
        try:
            spread_bps = float(cast(Any, coin_data.get('spread_bps')))
        except (TypeError, ValueError):
            spread_bps = float('nan')
        if not math.isfinite(spread_bps) or spread_bps > max_spread_bps:
            return {**attempt_meta, 'reason': 'spread_unavailable_or_above_limit'}
    estimate = build_cost_estimate(
        config, coin, current_price, position_size,
        quote=quote_from_record(coin_data, current_price, coin=coin))
    cost_block = execution_cost_block_reason(config, estimate)
    if cost_block is not None:
        logger.info(
            "\u26d4 Estimated execution cost blocked entry for %s: %s | %s",
            coin, cost_block, format_execution_cost_estimate(estimate))
        return {**attempt_meta, 'reason': cost_block}
    if hooks.news_veto is not None:
        vetoed, veto_reason = hooks.news_veto(coin, coin_data)
        if vetoed:
            logger.warning("News veto blocked BUY for %s: %s", coin, veto_reason)
            return {**attempt_meta, 'reason': f'news_veto:{veto_reason}'}
    if hooks.execute_trade(
        coin,
        "buy",
        current_price,
        position_size,
        atr=atr,
        signal_source=signal_source,
        signal_confidence=signal_confidence,
        recommendation=coin_data.get(
            'recommendation', 'HOLD'),
        reason='ENTRY',
        portfolio_value=portfolio_value,
    ):
        return None
    return {**attempt_meta, 'reason': 'execute_trade_failed'}
