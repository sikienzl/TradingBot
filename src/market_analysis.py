"""Market screening: which coins get a detailed analysis, and the analysis loop.

Layer-1 collaborator: the ``BotConfig`` is injected and the two pieces of
bot-owned state this cluster touches (the dynamic lossmaker exclusion set and
the per-coin analyser) arrive as explicit callables, so the volume gate, the
Top-N selection and the scored analysis map can be unit-tested without
constructing a :class:`CryptoTradingBot`. ``CryptoTradingBot`` keeps a thin
delegator for :func:`analyze_markets` and :func:`dynamic_excluded_coins` and
still owns the journal reader, the exchange and the per-coin indicator/ML
pipeline in :mod:`src.coin_analysis`.
"""
from __future__ import annotations

import logging
import math
import os
import time
from collections.abc import Callable
from typing import Any, cast

import pandas as pd

logger = logging.getLogger(__name__)


def _lossmaker_journal(
    config: Any, *, logger: logging.Logger = logger
) -> pd.DataFrame | None:
    """Read the performance journal when dynamic lossmaker screening is active.

    Returns ``None`` whenever there is nothing to screen: the feature is off,
    the journal is disabled or missing, unreadable, empty or lacks the columns
    the screening contract needs.
    """
    if not config.dynamic_lossmaker_exclusion_enabled:
        return None

    path = config.performance_log_file
    if not config.performance_log_enabled or not os.path.exists(path):
        return None

    try:
        df = pd.read_csv(path)
    except (
        OSError,
        UnicodeError,
        pd.errors.ParserError,
        pd.errors.EmptyDataError,
    ) as e:
        logger.warning(
            f"Journal could not be read for dynamic exclusions: {e}")
        return None

    required_columns = {'action', 'coin', 'pnl_base', 'reason'}
    if df.empty or not required_columns.issubset(df.columns):
        return None

    return df


def _recent_lossmaker_sells(df: pd.DataFrame, window: int) -> pd.DataFrame:
    """Keep the sells inside the recent screening window, newest slice first."""
    sells = df.loc[
        df['action'].fillna(
            '').astype(str).str.lower() == 'sell'
    ].copy()
    recent_window = sells.tail(window).copy()
    if recent_window.empty:
        return recent_window

    sells = recent_window.loc[
        recent_window['action'].fillna(
            '').astype(str).str.lower() == 'sell'
    ].copy()
    return sells


def _coin_is_lossmaker(group: pd.DataFrame, config: Any) -> bool:
    """Decide whether one coin's recent sells count as persistent underperformance."""
    if len(group) < config.dynamic_lossmaker_min_sells:
        return False

    pnl = pd.to_numeric(group['pnl_base'], errors='coerce').fillna(0.0)
    pnl_sum = float(pnl.sum())
    if pnl_sum > -config.dynamic_lossmaker_min_pnl_loss:
        return False

    win_rate_pct = float((pnl > 0).mean() * 100.0)
    if win_rate_pct > config.dynamic_lossmaker_max_win_rate_pct:
        return False

    reasons = group['reason'].fillna('').astype(str)
    max_hold_exit_ratio = float(
        reasons.str.contains(
            'MAX-HOLD-TIME', case=False, na=False).mean()
    )
    # The screening order stays verbatim, so the last threshold keeps its own
    # guard instead of an inlined negation.
    if max_hold_exit_ratio < config.dynamic_lossmaker_min_max_hold_exit_ratio:  # noqa: SIM103
        return False

    return True


def dynamic_excluded_coins(config: Any, *, logger: logging.Logger = logger) -> set[str]:
    """Builds a temporary exclusion set from recent sell-side underperformance."""
    df = _lossmaker_journal(config, logger=logger)
    if df is None:
        return set()

    sells = _recent_lossmaker_sells(df, config.dynamic_lossmaker_window)
    if sells.empty:
        return set()

    dynamic_exclusions: set[str] = set()
    for coin, group in sells.groupby('coin', dropna=True):
        if not _coin_is_lossmaker(group, config):
            continue

        dynamic_exclusions.add(str(coin).upper())

    return dynamic_exclusions


def _passes_volume_and_spread_gate(
    coin: str,
    data: dict,
    config: Any,
    dynamic_excluded_coins: set[str],
    max_spread_bps: float,
    *,
    logger: logging.Logger = logger,
) -> bool:
    """Decide whether one coin may reach the expensive per-coin analysis."""
    if coin in config.excluded_coins or coin in dynamic_excluded_coins:
        return False
    if data['volume'] < config.min_volume_base:
        return False
    if max_spread_bps > 0:
        try:
            spread_bps = float(cast(Any, data.get('spread_bps')))
        except (TypeError, ValueError):
            logger.info("Skipping %s before inference: spread is unavailable", coin)
            return False
        if not math.isfinite(spread_bps) or spread_bps > max_spread_bps:
            logger.info(
                "Skipping %s before inference: spread %.2f bps exceeds %.2f bps",
                coin, spread_bps, max_spread_bps)
            return False
    return True


def _filter_coins_by_volume(
    config: Any,
    market_data: dict[str, dict],
    dynamic_excluded_coins: set[str],
    *,
    logger: logging.Logger = logger,
) -> list[str]:
    """Exclusion, volume and spread gate for every coin in ``market_data``."""
    filtered_coins_by_volume = []
    max_spread_bps = float(getattr(config, 'max_entry_spread_bps', 0.0))
    for coin, data in market_data.items():
        if not _passes_volume_and_spread_gate(
            coin, data, config, dynamic_excluded_coins, max_spread_bps,
            logger=logger,
        ):
            continue
        filtered_coins_by_volume.append(coin)

    logger.info(
        f"Coins filtered by volume ({config.min_volume_base:,.0f} {config.base_currency} minimum): {len(filtered_coins_by_volume)}")
    return filtered_coins_by_volume


def _limit_to_top_n_by_volume(
    config: Any,
    market_data: dict[str, dict],
    filtered_coins_by_volume: list[str],
    *,
    logger: logging.Logger = logger,
) -> list[str]:
    """Keep only the Top-N coins by volume, or every coin below the limit."""
    # Select only the Top-N by volume for detailed analysis to limit API calls
    # or analyse all if TOP_N_FOR_ANALYSIS is very high
    if len(filtered_coins_by_volume) > config.top_n_for_analysis:
        # Sort by volume descending and select the Top-N
        sorted_by_volume = sorted(
            filtered_coins_by_volume, key=lambda c: market_data[c]['volume'], reverse=True)
        coins_for_detailed_analysis = sorted_by_volume[:config.top_n_for_analysis]
        logger.info(
            f"Running detailed analysis for top {config.top_n_for_analysis} coins (by volume).")
    else:
        coins_for_detailed_analysis = filtered_coins_by_volume
        logger.info(
            f"Running detailed analysis for all {len(coins_for_detailed_analysis)} high-volume coins.")
    return coins_for_detailed_analysis


def _append_open_position_coins(
    market_data: dict[str, dict],
    coins_for_detailed_analysis: list[str],
    extra_coins: list[str] | None,
) -> list[str]:
    """Re-add coins that must be analysed regardless of their volume rank."""
    # Always analyse open positions, even if they are not in the volume top-N.
    if extra_coins:
        for coin in extra_coins:
            if coin in market_data and coin not in coins_for_detailed_analysis:
                coins_for_detailed_analysis.append(coin)
    return coins_for_detailed_analysis


def select_analysis_coins(
    config: Any,
    market_data: dict[str, dict],
    dynamic_excluded_coins: set[str],
    extra_coins: list[str] | None = None,
    *,
    logger: logging.Logger = logger,
) -> list[str]:
    """Volume gate plus Top-N selection, with ``extra_coins`` always included."""
    filtered_coins_by_volume = _filter_coins_by_volume(
        config, market_data, dynamic_excluded_coins, logger=logger)
    coins_for_detailed_analysis = _limit_to_top_n_by_volume(
        config, market_data, filtered_coins_by_volume, logger=logger)
    return _append_open_position_coins(
        market_data, coins_for_detailed_analysis, extra_coins)


def analyze_markets(
    config: Any,
    dynamic_exclusions: Callable[[], set[str]],
    analyze_coin: Callable[[str, float], dict | None],
    market_data: dict[str, dict],
    extra_coins: list[str] | None = None,
    *,
    logger: logging.Logger = logger,
) -> dict[str, dict]:
    """Performs a comprehensive market analysis and returns recommendations."""
    dynamic_excluded_coins = dynamic_exclusions()
    if dynamic_excluded_coins:
        logger.info(
            "Dynamically excluded lossmaker coins: %s",
            ', '.join(sorted(dynamic_excluded_coins)),
        )
    coins_for_detailed_analysis = select_analysis_coins(
        config, market_data, dynamic_excluded_coins, extra_coins, logger=logger)

    analysis: dict[str, dict] = {}
    total_analysis_coins = len(coins_for_detailed_analysis)
    for idx, coin in enumerate(coins_for_detailed_analysis, start=1):
        logger.info(
            f"🔎 Analysis progress: {idx}/{total_analysis_coins} - {coin}")
        started_at = time.monotonic()
        current_price = market_data[coin]['price']
        coin_analysis = analyze_coin(coin, current_price)
        elapsed = time.monotonic() - started_at
        if elapsed >= config.slow_analysis_warning_seconds:
            logger.warning(
                f"Slow coin analysis for {coin}: {elapsed:.1f}s")
        if coin_analysis:
            analysis[coin] = {
                'coin': coin,
                'price': current_price,
                'volume': market_data[coin]['volume'],
                **{
                    key: market_data[coin][key]
                    for key in ('bid', 'ask', 'spread_bps')
                    if key in market_data[coin]
                },
                **coin_analysis
            }

    # Sort by score/recommendation
    sorted_analysis = dict(
        sorted(analysis.items(), key=lambda x: x[1]['score'], reverse=True))
    return sorted_analysis
