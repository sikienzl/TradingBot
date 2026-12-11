"""Startup building blocks for the trading bot.

Extracted from ``src.trading_bot`` so that startup validation, startup logging
and optional model loading can be tested and reused without importing the full
trading bot. All logic is copied verbatim from ``CryptoTradingBot.__init__``;
the only change is that the logger is passed in explicitly.

The live-mode scorecard gate is the one addition: enabling real orders
(``DRY_RUN=false``) is only accepted while a fresh ``GO`` scorecard verdict is
on disk, so the same evidence that gates model promotion also gates the
decision to place real orders. See :mod:`src.scorecard_gate`.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from src.inference_backend import build_tabular_predictor
from src.model_release import ActiveRelease, read_active_release, resolve_release_root
from src.scorecard_gate import (
    ScorecardGateSettings,
    ScorecardGateStatus,
    scorecard_gate_refusal,
    scorecard_gate_settings,
)

LIVE_MODE_ACTION = "Live trading (DRY_RUN=false)"


def evaluate_live_scorecard_gate(
    config: Any, settings: ScorecardGateSettings | None = None
) -> ScorecardGateStatus | None:
    """Evaluate the scorecard prerequisite for live execution.

    Returns ``None`` when the configuration does not place real orders, or when
    the operator switched the gate off deliberately. Otherwise returns the gate
    verdict, which is ``allowed=False`` for a missing, stale, malformed,
    ``HOLD``, ``NO-GO`` or ``ERROR`` scorecard marker.
    """
    if getattr(config, "dry_run", True):
        return None
    resolved = settings if settings is not None else scorecard_gate_settings()
    if not resolved.enabled:
        return None
    return resolved.evaluate()


def validate_live_scorecard_gate(
    config: Any, settings: ScorecardGateSettings | None = None
) -> ScorecardGateStatus | None:
    """Refuse live execution unless a fresh ``GO`` scorecard verdict backs it.

    Raises ``ValueError`` - the same failure mode as the other startup
    contradictions - so the process exits before the exchange client or the
    execution lock is created.
    """
    status = evaluate_live_scorecard_gate(config, settings)
    if status is None or status.allowed:
        return status
    resolved = settings if settings is not None else scorecard_gate_settings()
    raise ValueError(scorecard_gate_refusal(LIVE_MODE_ACTION, status, resolved))


def validate_startup_config(
    config: Any, settings: ScorecardGateSettings | None = None
) -> None:
    """Rejects startup configurations that contradict each other.

    Raises ``ValueError`` with the original messages from the bot
    constructor, and refuses live execution without a fresh ``GO`` scorecard
    verdict.
    """
    if config.simulation_initial_balance_from_kraken and (
        not config.dry_run or config.exchange_name != 'kraken'
        or config.base_currency != 'EUR'
    ):
        raise ValueError(
            "Kraken simulation initialization requires DRY_RUN, Kraken and EUR"
        )
    if (config.simulation_initial_balance_from_kraken and not config.simulate_data
            and (config.api_key or config.api_secret)):
        raise ValueError(
            "Public-market paper trading requires a previously initialized portfolio "
            "and no Kraken API credentials"
        )
    validate_live_scorecard_gate(config, settings)


def log_startup_details(
    logger: logging.Logger,
    config: Any,
    run_id: str,
    config_hash: str,
) -> None:
    """Emits the startup banner lines exactly as the constructor did."""
    logger.info(
        "Trading run started: run_id=%s config_hash=%s dry_run=%s simulated_data=%s",
        run_id,
        config_hash,
        config.dry_run,
        config.simulate_data,
    )
    if config.dry_run:
        logger.info(
            "DRY-RUN execution cost mode=%s fee_rate=%.6f slippage_rate=%.6f",
            'net_costs' if config.dry_run_costs_enabled else 'gross_legacy',
            config.dry_run_fee_rate if config.dry_run_costs_enabled else 0.0,
            config.dry_run_slippage_rate if config.dry_run_costs_enabled else 0.0,
        )
        if not config.dry_run_costs_enabled:
            logger.warning(
                "DRY-RUN results are gross of fees and slippage; set "
                "DRY_RUN_COSTS_ENABLED=true before judging profitability"
            )


def log_active_release(logger: logging.Logger, config: Any) -> ActiveRelease | None:
    """Log which paired model release this process is running, fail closed.

    Promotion, rollback and ``validate`` all report the release they acted on,
    but the running bot never said which release it loaded, so a swapped,
    dangling or edited release was invisible until a decision looked wrong.
    A deployment without ``TRADING_MODEL_RELEASE_ROOT`` logs nothing - paired
    releases are optional and the single-Pi profile may legitimately point the
    CatBoost predictor at a plain model directory.
    """
    release_root = resolve_release_root()
    if not release_root:
        return None
    active = read_active_release(release_root)
    if active is None:
        logger.warning(
            "No valid active model release under %s: the tabular model is not "
            "backed by a validated paired release. Run "
            "scripts/manage_model_release.py validate to inspect it.",
            release_root,
        )
        return None
    if not active.artifacts_verified:
        logger.error(
            "Active model release %s failed artifact verification (%s). "
            "Roll back to a known-good release before trading on this model.",
            active.release_id,
            active.problem,
        )
    else:
        logger.info(
            "Active model release: id=%s contract=%s features=%d "
            "training_data_sha256=%s artifacts verified",
            active.release_id,
            active.feature_contract,
            len(active.features),
            active.training_data_sha256,
        )
    model_path = str(getattr(config, "tabular_model_path", "") or "").strip()
    if model_path:
        try:
            loaded = Path(model_path).resolve()
            inside = loaded == active.release_path or active.release_path in loaded.parents
        except OSError:
            inside = False
        if not inside:
            logger.warning(
                "TABULAR_MODEL_PATH '%s' is outside the active model release %s; "
                "the bot is loading a model that the release manifest does not "
                "describe.",
                model_path,
                active.release_path,
            )
    return active


def load_ml_predictor(logger: logging.Logger, config: Any) -> Any:
    """Loads the optional rule/ML predictor (USE_ML_MODEL=True)."""
    ml_predictor = None
    if config.use_ml_model:
        try:
            from src.predict import TradingModelPredictor
            ml_predictor = TradingModelPredictor(
                config.model_path)
            logger.info(
                f"🤖 ML model loaded from '{config.model_path}'.")
        except (
            ImportError,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
            KeyError,
        ) as e:
            logger.warning(
                f"ML model could not be loaded: {e}. Using rule-based analysis only.")
    return ml_predictor


def load_tabular_predictor(logger: logging.Logger, config: Any) -> Any:
    """Loads the optional tabular model (Hailo remote or CatBoost).

    The backend cascade lives in :mod:`src.inference_backend`, where the Hailo
    and CPU backends are injected and the ``hailo -> CPU -> rules_only`` order is
    unit-testable without a Hailo package, device or endpoint.

    A deployment that uses paired releases also states which release it is
    running before the first prediction, so the log answers "which model served
    this decision?" without a second command. If a release root is configured,
    however, loading a tabular model requires a valid, verified active release
    and an in-release CPU model path. This prevents a damaged or dangling
    release from silently falling back to an untracked model.
    """
    if not getattr(config, "use_tabular_model", False):
        return None

    release_root = resolve_release_root()
    if release_root:
        active = log_active_release(logger, config)
        if active is None or not active.artifacts_verified:
            logger.error(
                "Tabular model loading blocked: the configured active model release "
                "is missing or failed artifact verification. Continuing with rules only."
            )
            return None

        model_path = str(getattr(config, "tabular_model_path", "") or "").strip()
        if model_path:
            try:
                loaded = Path(model_path).resolve()
                inside = loaded == active.release_path or active.release_path in loaded.parents
            except OSError:
                inside = False
            if not inside:
                logger.error(
                    "Tabular model loading blocked: TABULAR_MODEL_PATH '%s' is outside "
                    "active model release %s. Continuing with rules only.",
                    model_path,
                    active.release_path,
                )
                return None

    return build_tabular_predictor(logger, config)
