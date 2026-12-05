"""Walk-forward evaluation of the rule strategy on historical OHLCV candles.

Each fold picks, on its training window only, the best parameter set from a
small grid (the one with the highest in-sample PnL, and only if that PnL is
positive; otherwise the fold stands aside). The pick is then replayed on the
following out-of-sample window it has never seen. Out-of-sample trades are
pooled and judged with :mod:`src.return_statistics`, next to an equal-weight
buy-and-hold benchmark over the same windows. Fees and slippage are part of the
replay, so the reported returns are net.

Windows are calendar durations, not bar counts, so gaps in the data cannot
stretch a fold. The replay code (:mod:`src.historical_backtest`) is reused
unchanged.

    python -m scripts.walk_forward_backtest --file data/ohlcv_1h.csv \
        --train-days 90 --test-days 30
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import sys
from dataclasses import replace
from typing import Any

import pandas as pd

from src.historical_backtest import HistoricalRuleBacktester, ReplaySettings, load_ohlcv
from src.return_statistics import summarize_trade_returns

DEFAULT_SCORES = (60, 70)
DEFAULT_HOLDS_SECONDS = (3600, 14400, 86400)
Fold = tuple[pd.Timestamp, pd.Timestamp, pd.Timestamp, pd.Timestamp]


def build_folds(
    first: pd.Timestamp, last: pd.Timestamp, train_days: int, test_days: int
) -> list[Fold]:
    """Rolling ``(train_start, train_end, test_start, test_end)`` windows.

    ``train_end`` equals ``test_start`` and both ends are exclusive.
    """
    if train_days < 1 or test_days < 1:
        raise ValueError("train_days and test_days must be positive")
    folds: list[Fold] = []
    train_start = first
    while True:
        train_end = train_start + pd.Timedelta(days=train_days)
        test_end = train_end + pd.Timedelta(days=test_days)
        if test_end > last:
            return folds
        folds.append((train_start, train_end, train_end, test_end))
        train_start += pd.Timedelta(days=test_days)


def parameter_grid(
    base: ReplaySettings, scores: tuple[int, ...], holds: tuple[int, ...]
) -> list[ReplaySettings]:
    return [
        replace(base, min_entry_score=score, max_hold_seconds=hold)
        for score, hold in itertools.product(scores, holds)
    ]


def closed_trade_returns(trades: list[dict[str, Any]], fee_rate: float) -> list[float]:
    """Net return of every closed trade, as a fraction of its entry cost."""
    open_buys: dict[str, dict[str, Any]] = {}
    returns: list[float] = []
    for trade in trades:
        if trade["action"] == "buy":
            open_buys[trade["coin"]] = trade
        elif trade["action"] == "sell" and trade["coin"] in open_buys:
            buy = open_buys.pop(trade["coin"])
            cost = buy["price"] * buy["amount_coin"] * (1.0 + fee_rate)
            if cost > 0:
                returns.append(trade["pnl_base"] / cost)
    return returns


def buy_and_hold_return(data: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> float:
    """Equal-weight first-open to last-close return of every coin in the window."""
    window = data[(data["timestamp"] >= start) & (data["timestamp"] < end)]
    per_coin = []
    for _, coin_rows in window.groupby("coin"):
        coin_rows = coin_rows.sort_values("timestamp")
        per_coin.append(coin_rows["close"].iloc[-1] / coin_rows["open"].iloc[0] - 1.0)
    return sum(per_coin) / len(per_coin) if per_coin else 0.0


def _run(data: pd.DataFrame, settings: ReplaySettings, **window: pd.Timestamp) -> dict | None:
    try:
        return HistoricalRuleBacktester(data, settings).run(**window)
    except ValueError:
        return None  # no candles inside the window


def run_fold(
    data: pd.DataFrame, fold: Fold, grid: list[ReplaySettings]
) -> dict[str, Any]:
    train_start, train_end, test_start, test_end = fold
    window = data[(data["timestamp"] >= train_start) & (data["timestamp"] < test_end)]
    nano = pd.Timedelta(nanoseconds=1)
    scored = []
    for index, settings in enumerate(grid):
        result = _run(window, settings, end_time=train_end - nano)
        scored.append((result["pnl"] if result else -math.inf, index))
    best_pnl, best_index = max(scored, key=lambda item: (item[0], -item[1]))
    row: dict[str, Any] = {
        "train_start": train_start.isoformat(),
        "test_start": test_start.isoformat(),
        "test_end": test_end.isoformat(),
        "buy_and_hold_return": buy_and_hold_return(data, test_start, test_end),
        "chosen": None,
        "in_sample_pnl": None if best_pnl == -math.inf else best_pnl,
        "oos_return": 0.0,
        "oos_trades": 0,
        "oos_trade_returns": [],
    }
    if best_pnl <= 0:
        return row  # a losing in-sample pick is not traded
    chosen = grid[best_index]
    out = _run(window, chosen, start_time=test_start, end_time=test_end - nano)
    row["chosen"] = {
        "min_entry_score": chosen.min_entry_score,
        "max_hold_seconds": chosen.max_hold_seconds,
    }
    if out:
        row["oos_return"] = out["return_pct"] / 100.0
        row["oos_trades"] = out["closed_trades"]
        row["oos_trade_returns"] = closed_trade_returns(out["trades"], chosen.fee_rate)
    return row


def _compound(values: list[float]) -> float:
    total = 1.0
    for value in values:
        total *= 1.0 + value
    return total - 1.0


def run_walk_forward(
    data: pd.DataFrame,
    base: ReplaySettings,
    *,
    train_days: int,
    test_days: int,
    scores: tuple[int, ...] = DEFAULT_SCORES,
    holds: tuple[int, ...] = DEFAULT_HOLDS_SECONDS,
    seed: int = 0,
) -> dict[str, Any]:
    timestamps = data["timestamp"]
    folds = build_folds(timestamps.min(), timestamps.max(), train_days, test_days)
    if not folds:
        raise ValueError("data is too short for one train + test window")
    grid = parameter_grid(base, scores, holds)
    rows = [run_fold(data, fold, grid) for fold in folds]
    pooled = [r for row in rows for r in row["oos_trade_returns"]]
    return {
        "folds": rows,
        "oos_return_compounded": _compound([row["oos_return"] for row in rows]),
        "buy_and_hold_compounded": _compound([row["buy_and_hold_return"] for row in rows]),
        "folds_traded": sum(1 for row in rows if row["chosen"] is not None),
        "oos_trade_statistics": summarize_trade_returns(pooled, seed=seed),
    }


def format_report(result: dict[str, Any]) -> str:
    lines = ["test window                         pick (score/hold h)   IS pnl   OOS ret   trades   buy&hold"]
    for row in result["folds"]:
        chosen = row["chosen"]
        pick = f"{chosen['min_entry_score']}/{chosen['max_hold_seconds'] / 3600:g}" if chosen else "stand aside"
        pnl = "n/a" if row["in_sample_pnl"] is None else f"{row['in_sample_pnl']:+.2f}"
        lines.append(
            f"{row['test_start'][:10]} .. {row['test_end'][:10]}   {pick:<20}"
            f"{pnl:>8}  {row['oos_return'] * 100:+8.2f}%  {row['oos_trades']:>6}"
            f"  {row['buy_and_hold_return'] * 100:+8.2f}%"
        )
    stats = result["oos_trade_statistics"]
    lines += [
        "",
        f"folds traded         : {result['folds_traded']} / {len(result['folds'])}",
        f"OOS compounded       : {result['oos_return_compounded'] * 100:+.2f}%",
        f"buy & hold (equal wt): {result['buy_and_hold_compounded'] * 100:+.2f}%",
        f"pooled OOS trades    : {stats['trades']}",
    ]
    if stats["trades"] >= 2:
        low, high = stats["mean_return_ci95"] or (math.nan, math.nan)
        mean_line = (
            f"{stats['mean_return'] * 100:+.3f}%  "
            f"(95% CI {low * 100:+.3f}% .. {high * 100:+.3f}%)"
        )
        lines += [
            f"mean return / trade  : {mean_line}",
            f"probabilistic Sharpe : {stats['probabilistic_sharpe_ratio']:.3f}",
        ]
    lines.append(f"edge supported       : {'YES' if stats['edge_supported'] else 'NO'}")
    return "\n".join(lines)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--file", required=True)
    parser.add_argument("--train-days", type=int, default=90)
    parser.add_argument("--test-days", type=int, default=30)
    parser.add_argument("--fee-rate", type=float, default=0.002)
    parser.add_argument("--slippage", type=float, default=0.001)
    parser.add_argument("--scores", default=",".join(map(str, DEFAULT_SCORES)))
    parser.add_argument("--holds-seconds", default=",".join(map(str, DEFAULT_HOLDS_SECONDS)))
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    try:
        base = ReplaySettings(fee_rate=args.fee_rate, slippage=args.slippage)
        scores = tuple(int(v) for v in args.scores.split(",") if v.strip())
        holds = tuple(int(v) for v in args.holds_seconds.split(",") if v.strip())
        if not scores or not holds:
            raise ValueError("scores and holds-seconds need at least one value")
        data = load_ohlcv(args.file, base)
        result = run_walk_forward(
            data, base, train_days=args.train_days, test_days=args.test_days,
            scores=scores, holds=holds, seed=args.seed,
        )
    except (OSError, ValueError, pd.errors.ParserError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, default=str) if args.json else format_report(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
