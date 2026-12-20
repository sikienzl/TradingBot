"""Read-only market structure report for a training or snapshot CSV.

Answers what the candles actually look like between the model and the risk
layer: how volatile each coin is under three different estimators, whether its
moves persist or revert, and how one-sided the up/down sequence is. Every
number is a descriptor. Nothing here decides, sizes or vetoes an order, and a
missing value is reported as ``unknown`` instead of being read as zero risk.

    python -m scripts.market_structure_report \
        /data/trading-snapshot/combined-2026-12-17/training_data.csv \
        --window 120

The file is never written to and no exchange is contacted.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import pandas as pd

from src.information_measures import binned_entropy, sign_entropy
from src.training_data_io import load_validated_training_data, sha256_file
from src.volatility_estimators import (
    classify_regime,
    ewma_volatility,
    garman_klass_volatility,
    hurst_exponent,
    parkinson_volatility,
    variance_ratio,
)

EXIT_READ_ERROR = 2

OHLC_COLUMNS = ("open", "high", "low", "close")


def _finite_series(frame: pd.DataFrame, column: str) -> list[float] | None:
    """Column as a float list, or ``None`` when it is absent or not all finite."""
    if column not in frame.columns:
        return None
    values = pd.to_numeric(frame[column], errors="coerce").to_numpy(dtype=float)
    if values.size == 0 or not bool(pd.notna(values).all()):
        return None
    return [float(value) for value in values]


def _volatility_block(frame: pd.DataFrame) -> dict[str, float | None]:
    close = _finite_series(frame, "close")
    high = _finite_series(frame, "high")
    low = _finite_series(frame, "low")
    open_ = _finite_series(frame, "open")
    block: dict[str, float | None] = {
        "ewma": ewma_volatility(close) if close is not None else None,
        "parkinson": (
            parkinson_volatility(high, low) if high is not None and low is not None else None
        ),
        "garman_klass": (
            garman_klass_volatility(open_, high, low, close)
            if open_ is not None and high is not None and low is not None and close is not None
            else None
        ),
    }
    return block


def _structure_block(frame: pd.DataFrame) -> dict[str, float | str | None]:
    close = _finite_series(frame, "close")
    if close is None:
        return {
            "hurst_exponent": None,
            "variance_ratio": None,
            "regime": "unknown",
            "sign_entropy_bits": None,
            "return_entropy": None,
        }
    return {
        "hurst_exponent": hurst_exponent(close),
        "variance_ratio": variance_ratio(close),
        "regime": classify_regime(close),
        "sign_entropy_bits": sign_entropy(close),
        "return_entropy": binned_entropy(close),
    }


def _window_slice(frame: pd.DataFrame, window: int | None) -> pd.DataFrame:
    if window is None or len(frame) <= window:
        return frame
    return frame.iloc[-window:]


def measure_coin(frame: pd.DataFrame, *, window: int | None) -> dict[str, Any]:
    """Estimators over the whole coin history and over its most recent window."""
    bars = len(frame)
    recent = _window_slice(frame, window)
    return {
        "bars": bars,
        "recent_bars": len(recent),
        "first_timestamp": (
            frame["timestamp"].iloc[0].isoformat() if "timestamp" in frame.columns else None
        ),
        "last_timestamp": (
            frame["timestamp"].iloc[-1].isoformat() if "timestamp" in frame.columns else None
        ),
        "full": {**_volatility_block(frame), **_structure_block(frame)},
        "recent": {**_volatility_block(recent), **_structure_block(recent)},
    }


def build_report(
    df: pd.DataFrame,
    *,
    window: int,
    hurst_trend: float,
    hurst_revert: float,
    variance_lag: int,
) -> dict[str, Any]:
    """Per-coin descriptors plus the notes a reader needs to not over-read them."""
    regimes: dict[str, int] = {}
    per_coin: dict[str, Any] = {}
    for coin, rows in df.groupby("coin", sort=True):
        ordered = rows
        if "timestamp" in rows.columns:
            ordered = rows.sort_values("timestamp")
        measured = measure_coin(ordered, window=window)
        measured["full"].update(
            _regime_overrides(ordered, hurst_trend, hurst_revert, variance_lag)
        )
        per_coin[str(coin)] = measured
        label = str(measured["recent"]["regime"])
        regimes[label] = regimes.get(label, 0) + 1

    return {
        "read_only": True,
        "window_bars": window,
        "rows": len(df),
        "coins": len(per_coin),
        "per_coin": per_coin,
        "regime_counts_recent": regimes,
        "notes": [
            (
                "Rescaled-range Hurst is biased upward on short samples: a random "
                "walk of ~1000 bars reads about 0.6, so compare against that and "
                "not against 0.5."
            ),
            (
                "regime is 'random_walk' whenever Hurst and the variance ratio "
                "disagree, and 'unknown' when a statistic is unavailable; it is a "
                "descriptor and never a veto or a signal."
            ),
            (
                "Volatilities are per bar, not annualised. 'unknown' means the "
                "candles needed for that estimator are missing, not zero risk."
            ),
        ],
    }


def _regime_overrides(
    frame: pd.DataFrame,
    hurst_trend: float,
    hurst_revert: float,
    variance_lag: int,
) -> dict[str, float | str | None]:
    """Re-run the regime label with the thresholds the caller asked for."""
    close = _finite_series(frame, "close")
    if close is None:
        return {}
    return {
        "regime_tuned": classify_regime(
            close,
            trend_hurst=hurst_trend,
            revert_hurst=hurst_revert,
            lag=variance_lag,
        )
    }


def _fmt(value: float | None, digits: int = 5) -> str:
    return "unknown" if value is None else f"{value:.{digits}f}"


def format_report(report: dict[str, Any]) -> str:
    lines = [
        f"rows                 : {report['rows']}",
        f"coins                : {report['coins']}",
        f"recent window (bars) : {report['window_bars']}",
        f"recent regimes       : {report['regime_counts_recent']}",
    ]
    for coin, measured in sorted(report["per_coin"].items()):
        lines.append(f"\n{coin}  bars={measured['bars']}  {measured['first_timestamp']}"
                     f" .. {measured['last_timestamp']}")
        for scope in ("full", "recent"):
            block = measured[scope]
            label = "full history" if scope == "full" else f"last {measured['recent_bars']}"
            lines.append(
                f"  {label:<14} vol ewma/gk/parkinson="
                f"{_fmt(block['ewma'])}/{_fmt(block['garman_klass'])}"
                f"/{_fmt(block['parkinson'])}"
            )
            tuned = block.get("regime_tuned")
            regime = f"{block['regime']}" + (f" (tuned: {tuned})" if tuned else "")
            lines.append(
                f"  {'':<14} hurst={_fmt(block['hurst_exponent'], 3)}"
                f" variance_ratio={_fmt(block['variance_ratio'], 3)}"
                f" sign_entropy={_fmt(block['sign_entropy_bits'], 3)} regime={regime}"
            )
    lines.append("")
    lines.extend(f"note: {note}" for note in report["notes"])
    return "\n".join(lines)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("data_path", type=Path, help="training or snapshot CSV")
    parser.add_argument(
        "--window",
        type=int,
        default=120,
        help="bars of the trailing window reported next to the full history",
    )
    parser.add_argument("--hurst-trend", type=float, default=0.65)
    parser.add_argument("--hurst-revert", type=float, default=0.50)
    parser.add_argument("--variance-lag", type=int, default=4)
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    if args.window < 2 or args.variance_lag < 2:
        print("error: --window and --variance-lag must be at least 2", file=sys.stderr)
        return EXIT_READ_ERROR
    if not args.data_path.is_file():
        print(f"error: data file not found: {args.data_path}", file=sys.stderr)
        return EXIT_READ_ERROR
    try:
        df = load_validated_training_data(str(args.data_path))
    except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
        print(f"error: cannot read training data: {exc}", file=sys.stderr)
        return EXIT_READ_ERROR

    report = build_report(
        df,
        window=args.window,
        hurst_trend=args.hurst_trend,
        hurst_revert=args.hurst_revert,
        variance_lag=args.variance_lag,
    )
    report["data_path"] = str(args.data_path)
    report["source_sha256"] = sha256_file(args.data_path)
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
