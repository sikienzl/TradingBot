"""Long-running bot loop and its process-lifetime execution lock.

The loop is entered only after the live-mode scorecard gate has been checked
again. ``src.bot_bootstrap.validate_startup_config`` already refuses a live
configuration at construction time; repeating the check here covers a bot
object that is built elsewhere (tests, tooling, a future cluster supervisor)
and then started, and it records the accepted verdict in the log so an operator
can see which scorecard run authorised real orders.

Before the loop starts, the journalled live orders are compared with the
exchange order history (:mod:`src.fill_reconciliation`). That comparison is
read-only and never blocks startup: a mismatch is an operator finding, not a
reason to refuse trading, and the risk guardrails remain the only thing that
can stop an order.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any

from .bot_bootstrap import LIVE_MODE_ACTION, evaluate_live_scorecard_gate
from .fill_reconciliation import reconcile_and_report, resolve_reconciliation_config
from .fill_reconciliation_history import append_pass_from_env
from .fill_reconciliation_report import STATUS_UNMATCHED
from .scorecard_gate import scorecard_gate_refusal, scorecard_gate_settings
from .shared_safety_health import health_from_status, write_health_marker


def assert_live_scorecard_gate(bot: Any, logger: logging.Logger) -> None:
    """Refuse to start the loop in live mode without a fresh ``GO`` verdict."""
    config = getattr(bot, "config", None)
    if config is None or getattr(config, "dry_run", True):
        # Simulated trading never reaches the exchange, so no health evidence
        # is required and the scorecard markers are not read at all.
        return
    settings = scorecard_gate_settings()
    status = evaluate_live_scorecard_gate(config, settings)
    if status is None:
        # Only the explicit operator override can get here now that live mode
        # is established - say so loudly, it removes the last pre-trade gate.
        logger.warning(
            "Live trading started with the scorecard gate disabled by %s=false",
            "SCORECARD_GATE_ENABLED",
        )
        return
    if status.allowed:
        logger.info(
            "Live trading scorecard gate accepted: verdict=%s age=%.0fs",
            status.verdict,
            status.age_seconds or 0.0,
        )
        return
    raise ValueError(scorecard_gate_refusal(LIVE_MODE_ACTION, status, settings))


def run_fill_reconciliation(bot: Any, logger: logging.Logger) -> None:
    """Compare the journalled live orders with the exchange, log-only.

    Simulated trading has no exchange side to compare against, so the check is
    skipped there rather than reported as a gap. Everything else is delegated to
    :func:`src.fill_reconciliation.reconcile_and_report`, which already turns
    every failure into an incomplete report; the extra guard here only covers a
    bug in this call path, because a reconciliation problem must never be the
    reason a bot fails to start.

    Every pass is also appended to :mod:`src.fill_reconciliation_history`, which
    is what lets an operator answer "when did this mismatch appear" after the
    single-slot marker has been overwritten. The append never raises, and a
    history that cannot be written does not change what this function logs.
    """
    config = getattr(bot, "config", None)
    if config is None or getattr(config, "dry_run", True):
        return
    settings = resolve_reconciliation_config()
    if not settings.enabled:
        logger.info(
            "Fill reconciliation skipped: %s is disabled for this deployment",
            "TRADING_FILL_RECONCILIATION_ENABLED",
        )
        return
    try:
        report = reconcile_and_report(
            settings, exchange=getattr(bot, "exchange", None), log=logger
        )
    except Exception as exc:  # noqa: BLE001 - never let a report stop the bot
        logger.warning("Fill reconciliation did not run: %s", exc)
        return
    append_pass_from_env(report)
    if report.has_mismatches:
        findings = (
            report.quantity_mismatch
            + report.fee_mismatch
            + report.counts.get(STATUS_UNMATCHED, 0)
        )
        logger.warning(
            "Fill reconciliation found %d journalled live order(s) that do not "
            "match the exchange; see %s",
            findings,
            settings.report_file or "the log above",
        )


def run_bot(bot: Any, logger: logging.Logger) -> None:
    try:
        assert_live_scorecard_gate(bot, logger)
        with bot._execution_owner_lock:
            run_fill_reconciliation(bot, logger)
            _run_loop(bot, logger)
    finally:
        bot.analytics_writer.close()
        logger.info("👋 Bot stopped")


def publish_shared_safety_health(bot: Any, logger: logging.Logger) -> None:
    """Publish the shared-safety status the exporter turns into gauges.

    The marker records the state the store reported, including the disabled
    case, so a host without a shared store is visible instead of absent. A write
    failure is logged and ignored: the store itself is what authorises an order,
    and monitoring must never be the reason a trading iteration fails. The age
    gauge then goes stale, which is what the alert rules watch.
    """
    safety = getattr(bot, "_safety", None)
    if safety is None:
        return
    settings = getattr(safety, "settings", None)
    path = str(getattr(settings, "health_file", "") or "")
    if not path:
        return
    if write_health_marker(path, health_from_status(safety.status())):
        return
    logger.warning(
        "Shared safety health marker could not be written to %s; "
        "monitoring for the shared store is now stale.",
        path,
    )


def _run_loop(bot: Any, logger: logging.Logger) -> None:
    bot._log_startup_banner()
    try:
        while True:
            bot.iteration += 1
            iteration_started = time.monotonic()
            logger.info(
                f"\n🕒 Iteration {bot.iteration} - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

            bot._update_portfolio_balance()
            publish_shared_safety_health(bot, logger)
            if bot.config.simulation_initial_balance_from_kraken:
                bot.portfolio.simulation_iteration = bot.iteration

            current_market_data = bot._get_market_data()
            if not current_market_data:
                logger.error("No market data available. Skipping this iteration.")
                time.sleep(60)
                continue

            portfolio_value_live = bot.portfolio.get_value(
                {coin: data['price'] for coin, data in current_market_data.items()})
            bot._refresh_daily_anchor(portfolio_value_live)
            market_analysis = bot._analyze_markets(
                current_market_data,
                extra_coins=list(bot.portfolio.open_trades.keys()),
            )
            top_buy_recommendations = bot._select_entry_candidates(market_analysis)
            bot._execute_signal_exits(current_market_data, market_analysis)
            bot._open_new_positions(
                current_market_data,
                market_analysis,
                top_buy_recommendations,
                portfolio_value_live,
            )

            if bot.portfolio.open_trades:
                logger.info(
                    "💼 Monitoring %d open trades after %.1fs of iteration work...",
                    len(bot.portfolio.open_trades),
                    time.monotonic() - iteration_started,
                )
                bot._manage_open_trades(current_market_data, market_analysis)

            bot._log_portfolio_status(current_market_data, market_analysis)
            if bot.iteration % max(1, bot.config.performance_report_every) == 0:
                bot._log_performance_report()

            if bot.config.ai_copilot_enabled or bot.config.ai_copilot_benchmark_enabled:
                ai_snapshot = bot._ai_copilot_snapshot()
                bot._maybe_run_ai_copilot(ai_snapshot)
                bot._maybe_run_ai_copilot_benchmark(ai_snapshot)

            logger.info("⏳ Next analysis in %s seconds...", bot.config.check_interval)
            time.sleep(bot.config.check_interval)
    except KeyboardInterrupt:
        logger.info("\n🛑 Bot stopping...")