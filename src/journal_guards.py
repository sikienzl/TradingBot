"""Pure journal-analysis helpers used by the dynamic entry risk guards.

Extracted from ``src.trading_bot`` so the guard maths can be tested without
importing the full trading bot.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from datetime import datetime
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)


def _recent_sells_window(df: pd.DataFrame, window: int) -> pd.DataFrame | None:
    """Keep the last ``window`` sell rows, or ``None`` when there are none."""
    sells = df.loc[
        df["action"].fillna("").astype(str).str.lower() == "sell"
    ].copy()
    if sells.empty:
        return None

    recent_window = sells.tail(max(1, int(window))).copy()
    if recent_window.empty:
        return None

    return recent_window


def _normalize_sell_columns(recent_window: pd.DataFrame) -> None:
    """Coerce the screening columns both entry guards read, in place."""
    recent_window["signal_source"] = recent_window.get(
        "signal_source",
        pd.Series(index=recent_window.index, dtype=object),
    ).fillna("rules").astype(str).str.lower()
    recent_window["pnl_base"] = pd.to_numeric(
        recent_window["pnl_base"], errors="coerce"
    ).fillna(0.0)
    recent_window["hold_seconds"] = pd.to_numeric(
        recent_window.get(
            "hold_seconds",
            pd.Series(index=recent_window.index, dtype=float),
        ),
        errors="coerce",
    ).fillna(0.0)


def _lossmaker_screening_window(
    df: pd.DataFrame, window: int
) -> pd.DataFrame | None:
    """Prepare the pair screening window, or ``None`` when nothing can be screened.

    Returns ``None`` for an empty journal, a journal without the columns the
    pair contract needs, and a journal that holds no sell inside the window.
    """
    if df.empty:
        return None

    required_columns = {"action", "coin", "pnl_base"}
    if not required_columns.issubset(df.columns):
        return None

    recent_window = _recent_sells_window(df, window)
    if recent_window is None:
        return None

    recent_window["coin"] = recent_window["coin"].fillna(
        "").astype(str).str.upper()
    _normalize_sell_columns(recent_window)
    return recent_window


def _lossmaker_reason_column(recent_window: pd.DataFrame) -> pd.Series:
    """Take the exit-reason strings aligned to the screening window index."""
    return recent_window.get(
        "reason",
        pd.Series(index=recent_window.index, dtype=object),
    ).fillna("").astype(str)


def _pair_is_lossmaker(
    coin: str,
    signal_source: str,
    group: pd.DataFrame,
    recent_reasons: pd.Series,
    min_sells: int,
    max_win_rate_pct: float,
    min_pnl_loss: float,
    min_max_hold_exit_ratio: float,
    max_avg_hold_seconds: float,
) -> bool:
    """Decide whether one coin/source pair is a persistent short-hold lossmaker."""
    if not coin or not signal_source:
        return False
    if len(group) < max(1, int(min_sells)):
        return False

    pnl = pd.to_numeric(group["pnl_base"], errors="coerce").fillna(0.0)
    pnl_sum = float(pnl.sum())
    if pnl_sum > -float(min_pnl_loss):
        return False

    win_rate_pct = float((pnl > 0).mean() * 100.0)
    if win_rate_pct > float(max_win_rate_pct):
        return False

    avg_hold_seconds = float(
        pd.to_numeric(group["hold_seconds"],
                      errors="coerce").fillna(0.0).mean()
    )

    reasons = recent_reasons.loc[group.index]
    max_hold_exit_ratio = float(
        reasons.str.contains("MAX-HOLD-TIME", case=False, na=False).mean()
    )
    # The screening order stays verbatim, so the last threshold keeps its own
    # guard instead of an inlined negation.
    if (  # noqa: SIM103
        max_hold_exit_ratio < float(min_max_hold_exit_ratio)
        and avg_hold_seconds > float(max_avg_hold_seconds)
    ):
        return False

    return True


def _compute_dynamic_lossmaker_entry_pairs(
    df: pd.DataFrame,
    window: int,
    min_sells: int,
    max_win_rate_pct: float,
    min_pnl_loss: float,
    min_max_hold_exit_ratio: float,
    max_avg_hold_seconds: float,
) -> set[tuple[str, str]]:
    """Returns recent coin/source pairs that should be temporarily suppressed."""
    recent_window = _lossmaker_screening_window(df, window)
    if recent_window is None:
        return set()

    recent_reasons = _lossmaker_reason_column(recent_window)

    blocked_pairs: set[tuple[str, str]] = set()
    for (coin, signal_source), group in recent_window.groupby(["coin", "signal_source"], dropna=False):
        if not _pair_is_lossmaker(
            coin, signal_source, group, recent_reasons, min_sells,
            max_win_rate_pct, min_pnl_loss, min_max_hold_exit_ratio,
            max_avg_hold_seconds,
        ):
            continue

        blocked_pairs.add((str(coin).upper(), str(signal_source).lower()))

    return blocked_pairs


def _source_screening_window(df: pd.DataFrame, window: int) -> pd.DataFrame | None:
    """Prepare the per-source screening window, or ``None`` when nothing can be screened.

    Returns ``None`` for an empty journal, a journal without the columns the
    source contract needs, and a journal that holds no sell inside the window.
    """
    if df.empty:
        return None

    required_columns = {"action", "pnl_base"}
    if not required_columns.issubset(df.columns):
        return None

    recent_window = _recent_sells_window(df, window)
    if recent_window is None:
        return None

    _normalize_sell_columns(recent_window)
    return recent_window


def _source_is_degraded(
    source: str,
    group: pd.DataFrame,
    min_sells: int,
    min_pnl_loss: float,
    max_profit_factor: float,
    max_avg_hold_seconds: float,
) -> bool:
    """Decide whether one signal source shows losing short-hold churn."""
    if not source:
        return False
    if len(group) < max(1, int(min_sells)):
        return False

    pnl = pd.to_numeric(group["pnl_base"], errors="coerce").fillna(0.0)
    pnl_sum = float(pnl.sum())
    if pnl_sum > -float(min_pnl_loss):
        return False

    gross_profit = float(pnl[pnl > 0].sum())
    gross_loss = float(-pnl[pnl < 0].sum())
    profit_factor = (
        gross_profit / gross_loss) if gross_loss > 0 else 999.0
    if profit_factor > float(max_profit_factor):
        return False

    avg_hold_seconds = float(
        pd.to_numeric(group["hold_seconds"],
                      errors="coerce").fillna(0.0).mean()
    )
    # The screening order stays verbatim, so the last threshold keeps its own
    # guard instead of an inlined negation.
    if avg_hold_seconds > float(max_avg_hold_seconds):  # noqa: SIM103
        return False

    return True


def _compute_degraded_entry_sources(
    df: pd.DataFrame,
    window: int,
    min_sells: int,
    min_pnl_loss: float,
    max_profit_factor: float,
    max_avg_hold_seconds: float,
) -> set[str]:
    """Returns signal sources that recently underperform with short-hold churn."""
    recent_window = _source_screening_window(df, window)
    if recent_window is None:
        return set()

    degraded_sources: set[str] = set()
    for source, group in recent_window.groupby("signal_source", dropna=False):
        if not _source_is_degraded(
            source, group, min_sells, min_pnl_loss, max_profit_factor,
            max_avg_hold_seconds,
        ):
            continue

        degraded_sources.add(str(source).lower())

    return degraded_sources


def log_recent_pnl_guard_status(
    state: dict[str, Any],
    base_currency: str,
    stale_after_hours: float,
    *,
    logger: logging.Logger = logger,
) -> None:
    """Log one recent-PnL guard state the way the bot entry gate reports it."""
    active = bool(state.get('active', False))
    journal_age = state.get('journal_age_hours')
    freshness = (
        'unknown' if journal_age is None
        else 'stale' if state.get('journal_stale', False)
        else 'fresh'
    )
    log = logger.warning if active else logger.info
    log(
        "Recent PnL guard %s: trades=%d, pnl=%.6f %s, pf=%.4f, "
        "reason=%s, journal_age_hours=%s, journal_stale=%s, journal_freshness=%s, "
        "stale_after_hours=%.1f, latest_closed_trade=%s",
        'active' if active else 'inactive',
        int(state.get('recent_trades', 0)),
        float(state.get('recent_realized_pnl', 0.0)),
        base_currency,
        float(state.get('recent_profit_factor', 999.0)),
        str(state.get('reason', 'n/a')),
        f"{float(journal_age):.1f}" if journal_age is not None else "unknown",
        bool(state.get('journal_stale', False)),
        freshness,
        stale_after_hours,
        state.get('latest_closed_trade_at') or "unknown",
    )


def _compute_recent_pnl_guard_state(
    df: pd.DataFrame,
    window: int,
    min_trades: int,
    min_realized_pnl: float,
    max_profit_factor: float,
    stale_after_hours: float = 24.0,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Returns whether recent realized performance is weak enough to tighten entries."""
    result: dict[str, Any] = {
        "active": False,
        "recent_trades": 0,
        "recent_realized_pnl": 0.0,
        "recent_profit_factor": 999.0,
        "reason": "insufficient_data",
        "latest_closed_trade_at": None,
        "journal_age_hours": None,
        "journal_stale": False,
    }

    if df.empty or "action" not in df.columns or "pnl_base" not in df.columns:
        return result

    sells = df.loc[
        df["action"].fillna("").astype(str).str.lower() == "sell"
    ].copy()
    if sells.empty:
        return result

    recent = sells.tail(max(1, int(window))).copy()
    if recent.empty:
        return result

    pnl = pd.to_numeric(recent["pnl_base"], errors="coerce").fillna(0.0)
    recent_trades = len(recent)
    recent_realized_pnl = float(pnl.sum())
    gross_profit = float(pnl[pnl > 0].sum())
    gross_loss = float(-pnl[pnl < 0].sum())
    recent_profit_factor = (
        (gross_profit / gross_loss) if gross_loss > 0 else 999.0
    )
    if "timestamp" in sells.columns:
        timestamps = pd.to_datetime(
            sells["timestamp"], utc=True, errors="coerce").dropna()
        if not timestamps.empty:
            latest = timestamps.max()
            reference = pd.Timestamp.now(tz="UTC") if now is None else pd.Timestamp(now)
            if reference.tzinfo is None:
                reference = reference.tz_localize("UTC")
            else:
                reference = reference.tz_convert("UTC")
            age_hours = (reference - latest).total_seconds() / 3600.0
            result["latest_closed_trade_at"] = latest.isoformat()
            result["journal_age_hours"] = age_hours
            result["journal_stale"] = age_hours > stale_after_hours

    result["recent_trades"] = recent_trades
    result["recent_realized_pnl"] = recent_realized_pnl
    result["recent_profit_factor"] = recent_profit_factor

    if recent_trades < max(1, int(min_trades)):
        result["reason"] = "below_min_trades"
        return result

    if recent_realized_pnl < float(min_realized_pnl) and recent_profit_factor <= float(max_profit_factor):
        result["active"] = True
        result["reason"] = "negative_recent_pnl_and_low_pf"
    else:
        result["reason"] = "healthy_recent_window"

    return result


# --- journal-backed entry guards ---------------------------------------------
#
# The three helpers below are the entry-gate guard bodies the bot used to own.
# They read only the bot configuration and a journal frame obtained through the
# caller's reader, so the bot keeps nothing but a thin delegator and the guards
# stay testable without building a bot. The reader is called lazily: a disabled
# guard never touches the journal and never logs a read error.


def dynamic_excluded_entry_pairs(
    config: Any,
    frame_reader: Callable[[str], pd.DataFrame | None],
) -> set[tuple[str, str]]:
    """Builds a temporary exclusion set for recent coin/source entry pairs."""
    if not config.dynamic_lossmaker_exclusion_enabled:
        return set()

    df = frame_reader("dynamic entry pair exclusions")
    if df is None:
        return set()

    blocked_pairs = _compute_dynamic_lossmaker_entry_pairs(
        df,
        window=config.dynamic_lossmaker_window,
        min_sells=config.dynamic_lossmaker_min_sells,
        max_win_rate_pct=config.dynamic_lossmaker_max_win_rate_pct,
        min_pnl_loss=config.dynamic_lossmaker_min_pnl_loss,
        min_max_hold_exit_ratio=config.dynamic_lossmaker_min_max_hold_exit_ratio,
        max_avg_hold_seconds=max(
            float(config.uptrend_rules_fast_exit_seconds),
            60.0,
        ),
    )
    return blocked_pairs


def degraded_entry_sources(
    config: Any,
    frame_reader: Callable[[str], pd.DataFrame | None],
) -> set[str]:
    """Builds a temporary blocklist for weak signal sources in fallback paths."""
    if not config.dynamic_lossmaker_exclusion_enabled:
        return set()

    df = frame_reader("dynamic source exclusions")
    if df is None:
        return set()

    return _compute_degraded_entry_sources(
        df,
        window=config.dynamic_lossmaker_window,
        min_sells=config.dynamic_lossmaker_min_sells,
        min_pnl_loss=config.dynamic_lossmaker_min_pnl_loss,
        max_profit_factor=1.0,
        max_avg_hold_seconds=max(
            float(config.uptrend_rules_fast_exit_seconds),
            120.0,
        ),
    )


def recent_pnl_guard_state(
    config: Any,
    frame_reader: Callable[[str], pd.DataFrame | None],
) -> dict[str, Any]:
    """Builds a recent realized-PnL guard state to tighten entries in weak phases."""
    if not config.recent_pnl_guard_enabled:
        return {
            "active": False,
            "recent_trades": 0,
            "recent_realized_pnl": 0.0,
            "recent_profit_factor": 999.0,
            "reason": "disabled",
        }

    df = frame_reader("recent PnL guard")
    if df is None:
        # A broken journal and an absent journal are different reasons.
        readable = (
            config.performance_log_enabled
            and os.path.exists(config.performance_log_file)
        )
        reason = "journal_read_error" if readable else "journal_missing"
        return {
            "active": False,
            "recent_trades": 0,
            "recent_realized_pnl": 0.0,
            "recent_profit_factor": 999.0,
            "reason": reason,
        }

    return _compute_recent_pnl_guard_state(
        df,
        window=config.recent_pnl_guard_window,
        min_trades=config.recent_pnl_guard_min_trades,
        min_realized_pnl=config.recent_pnl_guard_min_realized_pnl,
        max_profit_factor=config.recent_pnl_guard_max_profit_factor,
        stale_after_hours=config.recent_pnl_guard_stale_hours,
    )
