"""Read-only robustness report for a trade journal.

Answers whether the realised trades are evidence of an edge or noise: bootstrap
interval of the mean return, win-rate interval, Probabilistic Sharpe Ratio,
Monte Carlo drawdown and a conservative Kelly ceiling. Dry-run journals are
usually gross of fees, so ``--round-trip-cost-pct`` subtracts a cost per trade
before judging. The script never writes to the journal and never touches an
exchange.

    python -m scripts.trade_robustness_report trade_journal.csv \
        --round-trip-cost-pct 0.6
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from pathlib import Path
from typing import Any

from src.return_statistics import summarize_trade_returns

EXIT_NO_EDGE = 3


def load_sell_returns(
    path: Path, *, coin: str | None = None
) -> tuple[list[float], dict[str, int]]:
    """Per-trade decimal returns of closed sells, plus counts of skipped rows.

    ``pnl_pct`` is journalled in percent, so ``0.158`` means 0.158 %. Rows
    without a usable value (for example a live sell without net accounting)
    are counted and skipped, never read as zero.
    """
    returns: list[float] = []
    skipped = {"not_sell": 0, "wrong_coin": 0, "missing_pnl_pct": 0}
    with path.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            if (row.get("action") or "").strip().lower() != "sell":
                skipped["not_sell"] += 1
                continue
            if coin and (row.get("coin") or "").strip().upper() != coin.upper():
                skipped["wrong_coin"] += 1
                continue
            try:
                value = float(row.get("pnl_pct") or "")
            except ValueError:
                skipped["missing_pnl_pct"] += 1
                continue
            if not math.isfinite(value):
                skipped["missing_pnl_pct"] += 1
                continue
            returns.append(value / 100.0)
    return returns, skipped


def _half_means(returns: list[float]) -> tuple[float, float] | None:
    if len(returns) < 4:
        return None
    mid = len(returns) // 2
    first, second = returns[:mid], returns[mid:]
    return sum(first) / len(first), sum(second) / len(second)


def build_report(
    returns: list[float],
    skipped: dict[str, int],
    *,
    round_trip_cost_pct: float,
    n_resamples: int,
    seed: int,
) -> dict[str, Any]:
    cost = round_trip_cost_pct / 100.0
    report = summarize_trade_returns(
        returns, round_trip_cost=cost, n_resamples=n_resamples, seed=seed
    )
    halves = _half_means([r - cost for r in returns])
    report["first_half_mean"], report["second_half_mean"] = halves or (None, None)
    report["skipped_rows"] = skipped
    return report


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:+.3f}%"


def _track_record(trades: int | None) -> str:
    return "no edge" if trades is None else f"{trades} trades"


def format_report(report: dict[str, Any]) -> str:
    lines = [
        f"trades analysed      : {report['trades']}",
        f"round-trip cost      : {report['round_trip_cost'] * 100:.3f}%",
    ]
    if report["trades"] >= 2:
        low, high = report["mean_return_ci95"] or (None, None)
        w_low, w_high = report["win_rate_ci95"]
        mc = report["monte_carlo"] or {}
        mean_line = f"{_pct(report['mean_return'])}  (95% CI {_pct(low)} .. {_pct(high)})"
        win_line = (
            f"{report['win_rate'] * 100:.1f}%  "
            f"(95% CI {w_low * 100:.1f}% .. {w_high * 100:.1f}%)"
        )
        ratios = f"{report['sharpe_per_trade']:.3f} / {report['sortino_per_trade']:.3f} (per trade)"
        halves = f"{_pct(report['first_half_mean'])} / {_pct(report['second_half_mean'])}"
        drawdown = (
            f"{mc.get('drawdown_p95', 0) * 100:.1f}% / {mc.get('drawdown_p99', 0) * 100:.1f}%"
        )
        lines += [
            f"mean return / trade  : {mean_line}",
            f"win rate             : {win_line}",
            f"sharpe / sortino     : {ratios}",
            f"probabilistic Sharpe : {report['probabilistic_sharpe_ratio']:.3f}",
            f"min track record     : {_track_record(report['min_track_record_length'])}",
            f"kelly ceiling        : {report['kelly_fraction'] * 100:.2f}% of equity",
            f"first/second half    : {halves}",
            f"MC drawdown p95/p99  : {drawdown}",
            f"MC loss probability  : {mc.get('loss_probability', 0) * 100:.1f}%",
        ]
    lines.append(f"edge supported       : {'YES' if report['edge_supported'] else 'NO'}")
    return "\n".join(lines)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("journal", type=Path, help="trade_journal.csv to analyse")
    parser.add_argument("--coin", help="restrict to one coin, e.g. ETH")
    parser.add_argument(
        "--round-trip-cost-pct",
        type=float,
        default=0.0,
        help="fees plus slippage per round trip in percent, subtracted from every trade",
    )
    parser.add_argument("--resamples", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument(
        "--require-edge",
        action="store_true",
        help=f"exit with {EXIT_NO_EDGE} when no statistically supported edge is found",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    if args.round_trip_cost_pct < 0 or args.resamples < 1:
        print("error: cost must be >= 0 and resamples >= 1", file=sys.stderr)
        return 2
    try:
        returns, skipped = load_sell_returns(args.journal, coin=args.coin)
    except OSError as exc:
        print(f"error: cannot read journal: {exc}", file=sys.stderr)
        return 2
    report = build_report(
        returns,
        skipped,
        round_trip_cost_pct=args.round_trip_cost_pct,
        n_resamples=args.resamples,
        seed=args.seed,
    )
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else format_report(report))
    if args.require_edge and not report["edge_supported"]:
        return EXIT_NO_EDGE
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
