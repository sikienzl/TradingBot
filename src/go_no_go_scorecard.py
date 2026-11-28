import argparse
import json

import numpy as np
import pandas as pd

from src.api_models import (
    ScorecardMetrics,
    ScorecardResponse,
    ScorecardResult,
    ScorecardThresholds,
    ScorecardVerdict,
)


class ScorecardDataError(ValueError):
    pass


def _safe_float(series: pd.Series) -> pd.Series:
    return pd.to_numeric(series, errors="coerce").fillna(0.0)


def _max_drawdown_base(equity_curve: pd.Series) -> float:
    if equity_curve.empty:
        return 0.0
    running_max = equity_curve.cummax()
    drawdown = equity_curve - running_max
    return float(drawdown.min()) if not drawdown.empty else 0.0


def _hard_fail_reasons(
    closed_trades: int,
    min_closed_trades: int,
    realized_pnl: float,
    profit_factor: float,
    max_drawdown_pct: float,
    max_allowed_drawdown_pct: float,
) -> list[str]:
    """Collect the hard no-go conditions, in evaluation order."""
    reasons: list[str] = []

    # Hard no-go conditions
    if closed_trades < max(1, int(min_closed_trades * 0.5)):
        reasons.append(
            f"Too few closed trades: {closed_trades} < {max(1, int(min_closed_trades * 0.5))} (Hard-Fail)"
        )
    if realized_pnl <= 0:
        reasons.append(
            f"Realized PnL not positive: {realized_pnl:.6f} (Hard-Fail)")
    if profit_factor < 1.0:
        reasons.append(
            f"Profit factor below 1.0: {profit_factor:.4f} (Hard-Fail)")
    if max_drawdown_pct > max_allowed_drawdown_pct * 1.5:
        reasons.append(
            f"Max drawdown significantly too high: {max_drawdown_pct:.2f}% > {max_allowed_drawdown_pct * 1.5:.2f}% (Hard-Fail)"
        )

    return reasons


def _baseline_soft_fail_reasons(
    closed_trades: int,
    min_closed_trades: int,
    win_rate: float,
    min_win_rate: float,
    profit_factor: float,
    min_profit_factor: float,
    avg_pnl: float,
    min_avg_pnl: float,
    max_drawdown_pct: float,
    max_allowed_drawdown_pct: float,
) -> list[str]:
    """Collect soft fails on the all-time metrics, in evaluation order."""
    soft_fails: list[str] = []
    if closed_trades < min_closed_trades:
        soft_fails.append(
            f"Trade count still too low: {closed_trades} < {min_closed_trades}")
    if win_rate < min_win_rate:
        soft_fails.append(
            f"Win rate too low: {win_rate:.2f}% < {min_win_rate:.2f}%")
    if profit_factor < min_profit_factor:
        soft_fails.append(
            f"Profit factor too low: {profit_factor:.4f} < {min_profit_factor:.4f}")
    if avg_pnl < min_avg_pnl:
        soft_fails.append(
            f"Avg PnL/trade too low: {avg_pnl:.6f} < {min_avg_pnl:.6f}")
    if max_drawdown_pct > max_allowed_drawdown_pct:
        soft_fails.append(
            f"Max drawdown too high: {max_drawdown_pct:.2f}% > {max_allowed_drawdown_pct:.2f}%")

    return soft_fails


def _recent_window_soft_fail_reasons(
    recent_closed_trades: int,
    recent_realized_pnl: float,
    min_recent_realized_pnl: float,
    recent_win_rate: float,
    min_recent_win_rate: float,
) -> list[str]:
    """Collect soft fails on the rolling recent-trades window."""
    soft_fails: list[str] = []
    if recent_closed_trades > 0 and recent_realized_pnl < min_recent_realized_pnl:
        soft_fails.append(
            f"Recent PnL too low: {recent_realized_pnl:.6f} < {min_recent_realized_pnl:.6f}"
        )

    if recent_closed_trades > 0 and recent_win_rate < min_recent_win_rate:
        soft_fails.append(
            f"Recent win rate too low: {recent_win_rate:.2f}% < {min_recent_win_rate:.2f}%"
        )

    return soft_fails


def _source_delta_soft_fail_reasons(
    catboost_closed_trades: int,
    catboost_realized_pnl: float,
    rules_closed_trades: int,
    rules_realized_pnl: float,
    min_catboost_vs_rules_pnl_delta: float,
    min_source_trades_for_delta: int,
) -> list[str]:
    """Collect the soft fail when CatBoost trails rules by too much PnL."""
    soft_fails: list[str] = []
    source_samples_ok = (
        catboost_closed_trades >= min_source_trades_for_delta
        and rules_closed_trades >= min_source_trades_for_delta
    )
    if source_samples_ok:
        delta = catboost_realized_pnl - rules_realized_pnl
        if delta < min_catboost_vs_rules_pnl_delta:
            soft_fails.append(
                "CatBoost underperforms rules too much: "
                f"delta={delta:.6f} < {min_catboost_vs_rules_pnl_delta:.6f}"
            )

    return soft_fails


def _evaluate_verdict(
    closed_trades: int,
    min_closed_trades: int,
    realized_pnl: float,
    win_rate: float,
    min_win_rate: float,
    profit_factor: float,
    min_profit_factor: float,
    avg_pnl: float,
    min_avg_pnl: float,
    max_drawdown_pct: float,
    max_allowed_drawdown_pct: float,
    recent_closed_trades: int = 0,
    recent_realized_pnl: float = 0.0,
    min_recent_realized_pnl: float = -1e18,
    recent_win_rate: float = 0.0,
    min_recent_win_rate: float = 0.0,
    catboost_closed_trades: int = 0,
    catboost_realized_pnl: float = 0.0,
    rules_closed_trades: int = 0,
    rules_realized_pnl: float = 0.0,
    min_catboost_vs_rules_pnl_delta: float = -1e18,
    min_source_trades_for_delta: int = 0,
) -> ScorecardResult:
    reasons = _hard_fail_reasons(
        closed_trades=closed_trades,
        min_closed_trades=min_closed_trades,
        realized_pnl=realized_pnl,
        profit_factor=profit_factor,
        max_drawdown_pct=max_drawdown_pct,
        max_allowed_drawdown_pct=max_allowed_drawdown_pct,
    )

    if reasons:
        return ScorecardResult(verdict=ScorecardVerdict.NO_GO, reasons=reasons)

    soft_fails = _baseline_soft_fail_reasons(
        closed_trades=closed_trades,
        min_closed_trades=min_closed_trades,
        win_rate=win_rate,
        min_win_rate=min_win_rate,
        profit_factor=profit_factor,
        min_profit_factor=min_profit_factor,
        avg_pnl=avg_pnl,
        min_avg_pnl=min_avg_pnl,
        max_drawdown_pct=max_drawdown_pct,
        max_allowed_drawdown_pct=max_allowed_drawdown_pct,
    )
    soft_fails.extend(
        _recent_window_soft_fail_reasons(
            recent_closed_trades=recent_closed_trades,
            recent_realized_pnl=recent_realized_pnl,
            min_recent_realized_pnl=min_recent_realized_pnl,
            recent_win_rate=recent_win_rate,
            min_recent_win_rate=min_recent_win_rate,
        )
    )
    soft_fails.extend(
        _source_delta_soft_fail_reasons(
            catboost_closed_trades=catboost_closed_trades,
            catboost_realized_pnl=catboost_realized_pnl,
            rules_closed_trades=rules_closed_trades,
            rules_realized_pnl=rules_realized_pnl,
            min_catboost_vs_rules_pnl_delta=min_catboost_vs_rules_pnl_delta,
            min_source_trades_for_delta=min_source_trades_for_delta,
        )
    )

    if soft_fails:
        return ScorecardResult(verdict=ScorecardVerdict.HOLD, reasons=soft_fails)

    return ScorecardResult(verdict=ScorecardVerdict.GO, reasons=["All defined scorecard criteria met."])


def _compute_metrics(df: pd.DataFrame, starting_capital: float, recent_trades_window: int = 100) -> ScorecardMetrics:
    sells = df[df["action"] == "sell"].copy()
    closed = len(sells)

    realized_pnl = float(sells["pnl_base"].sum()) if closed > 0 else 0.0
    avg_pnl = float(sells["pnl_base"].mean()) if closed > 0 else 0.0
    win_rate = float((sells["pnl_base"] > 0).mean()
                     * 100.0) if closed > 0 else 0.0
    break_even_trades = int((sells["pnl_base"] == 0).sum())

    gross_profit = float(sells.loc[sells["pnl_base"] > 0, "pnl_base"].sum())
    gross_loss = float(-sells.loc[sells["pnl_base"] < 0, "pnl_base"].sum())
    # Cap at 999.0 so the value remains JSON-serialisable (JSON has no Infinity literal).
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else 999.0

    equity = (
        pd.concat(
            [
                pd.Series([starting_capital], dtype=float),
                starting_capital + sells["pnl_base"].cumsum().reset_index(drop=True),
            ],
            ignore_index=True,
        )
        if closed > 0
        else pd.Series(dtype=float)
    )
    max_dd_base = _max_drawdown_base(equity)
    max_dd_pct = abs(max_dd_base) / max(starting_capital, 1e-9) * 100.0

    recent = sells.tail(max(1, int(recent_trades_window))).copy()
    recent_closed = len(recent)
    recent_realized_pnl = float(
        recent["pnl_base"].sum()) if recent_closed > 0 else 0.0
    recent_win_rate = float(
        (recent["pnl_base"] > 0).mean() * 100.0) if recent_closed > 0 else 0.0
    recent_break_even_trades = int((recent["pnl_base"] == 0).sum())

    signal_source = sells.get("signal_source", pd.Series(
        index=sells.index, dtype=object)).fillna("").astype(str).str.strip().str.lower()
    catboost_sells = sells[signal_source == "catboost"]
    rules_sells = sells[signal_source == "rules"]
    catboost_closed = len(catboost_sells)
    rules_closed = len(rules_sells)
    catboost_break_even_trades = int(
        (catboost_sells["pnl_base"] == 0).sum())
    rules_break_even_trades = int((rules_sells["pnl_base"] == 0).sum())
    catboost_realized_pnl = float(
        catboost_sells["pnl_base"].sum()) if catboost_closed > 0 else 0.0
    rules_realized_pnl = float(
        rules_sells["pnl_base"].sum()) if rules_closed > 0 else 0.0
    catboost_vs_rules_pnl_delta = catboost_realized_pnl - rules_realized_pnl

    return ScorecardMetrics(
        closed_trades=closed,
        break_even_trades=break_even_trades,
        realized_pnl=realized_pnl,
        avg_pnl=avg_pnl,
        win_rate=win_rate,
        gross_profit=gross_profit,
        gross_loss=gross_loss,
        profit_factor=profit_factor,
        max_drawdown_base=max_dd_base,
        max_drawdown_pct=max_dd_pct,
        recent_closed_trades=recent_closed,
        recent_break_even_trades=recent_break_even_trades,
        recent_realized_pnl=recent_realized_pnl,
        recent_win_rate=recent_win_rate,
        catboost_closed_trades=catboost_closed,
        catboost_break_even_trades=catboost_break_even_trades,
        catboost_realized_pnl=catboost_realized_pnl,
        rules_closed_trades=rules_closed,
        rules_break_even_trades=rules_break_even_trades,
        rules_realized_pnl=rules_realized_pnl,
        catboost_vs_rules_pnl_delta=catboost_vs_rules_pnl_delta,
    )


def _print_hold_due_to_missing_data(file_path: str, reason: str) -> None:
    print("=== Go/No-Go Scorecard ===")
    print(f"File:                 {file_path}")
    print("Closed trades:        0")
    print("VERDICT:              HOLD")
    print("\nReason(s):")
    print(f"- {reason}")


def evaluate_scorecard(
    file_path: str = "trade_journal.csv",
    base_currency: str = "EUR",
    lookback_days: int = 0,
    starting_capital: float = 20.0,
    min_closed_trades: int = 200,
    min_win_rate: float = 45.0,
    min_profit_factor: float = 1.2,
    min_avg_pnl: float = 0.0,
    max_drawdown_pct: float = 10.0,
    recent_trades_window: int = 100,
    min_recent_realized_pnl: float = 0.0,
    min_recent_win_rate: float = 45.0,
    min_catboost_vs_rules_pnl_delta: float = -0.05,
    min_source_trades_for_delta: int = 50,
) -> ScorecardResponse:
    try:
        df = pd.read_csv(file_path)
    except FileNotFoundError as exc:
        raise ScorecardDataError(
            "Journal file not found; scorecard cannot evaluate recent trading data in this environment."
        ) from exc

    if df.empty or "action" not in df.columns:
        raise ScorecardDataError(
            "Journal file is empty or invalid (required column 'action' missing); collect valid trades before evaluating the scorecard."
        )

    if "timestamp" in df.columns:
        df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")
        if lookback_days > 0:
            cutoff = pd.Timestamp.now(
                tz=None) - pd.Timedelta(days=lookback_days)
            df = df[df["timestamp"] >= cutoff].copy()

    if df.empty:
        if lookback_days > 0:
            raise ScorecardDataError(
                f"No data in the selected lookback window (last {lookback_days} day(s)); collect more recent trades or use --lookback-days 0."
            )
        raise ScorecardDataError(
            "No data available in the journal yet; collect trades before evaluating the scorecard."
        )

    df["pnl_base"] = _safe_float(df.get("pnl_base", pd.Series(dtype=float)))

    metrics = _compute_metrics(
        df,
        starting_capital,
        recent_trades_window=recent_trades_window,
    )

    result = _evaluate_verdict(
        closed_trades=metrics.closed_trades,
        min_closed_trades=min_closed_trades,
        realized_pnl=metrics.realized_pnl,
        win_rate=metrics.win_rate,
        min_win_rate=min_win_rate,
        profit_factor=metrics.profit_factor,
        min_profit_factor=min_profit_factor,
        avg_pnl=metrics.avg_pnl,
        min_avg_pnl=min_avg_pnl,
        max_drawdown_pct=metrics.max_drawdown_pct,
        max_allowed_drawdown_pct=max_drawdown_pct,
        recent_closed_trades=metrics.recent_closed_trades,
        recent_realized_pnl=metrics.recent_realized_pnl,
        min_recent_realized_pnl=min_recent_realized_pnl,
        recent_win_rate=metrics.recent_win_rate,
        min_recent_win_rate=min_recent_win_rate,
        catboost_closed_trades=metrics.catboost_closed_trades,
        catboost_realized_pnl=metrics.catboost_realized_pnl,
        rules_closed_trades=metrics.rules_closed_trades,
        rules_realized_pnl=metrics.rules_realized_pnl,
        min_catboost_vs_rules_pnl_delta=min_catboost_vs_rules_pnl_delta,
        min_source_trades_for_delta=min_source_trades_for_delta,
    )

    thresholds = ScorecardThresholds(
        min_closed_trades=min_closed_trades,
        min_win_rate=min_win_rate,
        min_profit_factor=min_profit_factor,
        min_avg_pnl=min_avg_pnl,
        max_drawdown_pct=max_drawdown_pct,
        recent_trades_window=recent_trades_window,
        min_recent_realized_pnl=min_recent_realized_pnl,
        min_recent_win_rate=min_recent_win_rate,
        min_catboost_vs_rules_pnl_delta=min_catboost_vs_rules_pnl_delta,
        min_source_trades_for_delta=min_source_trades_for_delta,
        starting_capital=starting_capital,
        lookback_days=lookback_days,
    )

    return ScorecardResponse(
        source_file=file_path,
        base_currency=base_currency,
        metrics=metrics,
        verdict=result.verdict,
        reasons=result.reasons,
        thresholds=thresholds,
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Go/No-Go scorecard based on the trade journal")
    parser.add_argument("--file", default="trade_journal.csv",
                        help="Path to the journal file")
    parser.add_argument("--base-currency", default="EUR",
                        help="Display base currency")
    parser.add_argument("--lookback-days", type=int, default=0,
                        help="Evaluate only trades from the last N days (0 = all)")
    parser.add_argument("--starting-capital", type=float, default=20.0,
                        help="Starting capital in base currency for drawdown percentage")

    # Scorecard thresholds
    parser.add_argument("--min-closed-trades", type=int, default=200,
                        help="Minimum number of closed trades for GO")
    parser.add_argument("--min-win-rate", type=float, default=45.0,
                        help="Minimum win rate in percent")
    parser.add_argument("--min-profit-factor", type=float, default=1.2,
                        help="Minimum profit factor")
    parser.add_argument("--min-avg-pnl", type=float, default=0.0,
                        help="Minimum avg PnL per sell")
    parser.add_argument("--max-drawdown-pct", type=float, default=10.0,
                        help="Maximum drawdown as percentage of starting capital")
    parser.add_argument("--recent-trades-window", type=int, default=100,
                        help="Number of most recent sells used for rolling metrics")
    parser.add_argument("--min-recent-realized-pnl", type=float, default=0.0,
                        help="Minimum realized PnL across recent-trades-window sells")
    parser.add_argument("--min-recent-win-rate", type=float, default=45.0,
                        help="Minimum win rate across recent-trades-window sells")
    parser.add_argument("--min-catboost-vs-rules-pnl-delta", type=float, default=-0.05,
                        help="Minimum allowed CatBoost-vs-Rules realized-PnL delta (catboost - rules)")
    parser.add_argument("--min-source-trades-for-delta", type=int, default=50,
                        help="Minimum sells per source required before applying CatBoost-vs-Rules delta gate")
    parser.add_argument("--metrics-json", default="",
                        help="Optional path to write structured scorecard metrics as JSON")

    args = parser.parse_args()

    try:
        response = evaluate_scorecard(
            file_path=args.file,
            base_currency=args.base_currency,
            lookback_days=args.lookback_days,
            starting_capital=args.starting_capital,
            min_closed_trades=args.min_closed_trades,
            min_win_rate=args.min_win_rate,
            min_profit_factor=args.min_profit_factor,
            min_avg_pnl=args.min_avg_pnl,
            max_drawdown_pct=args.max_drawdown_pct,
            recent_trades_window=args.recent_trades_window,
            min_recent_realized_pnl=args.min_recent_realized_pnl,
            min_recent_win_rate=args.min_recent_win_rate,
            min_catboost_vs_rules_pnl_delta=args.min_catboost_vs_rules_pnl_delta,
            min_source_trades_for_delta=args.min_source_trades_for_delta,
        )
    except ScorecardDataError as exc:
        _print_hold_due_to_missing_data(args.file, str(exc))
        raise SystemExit(2) from exc

    if args.metrics_json:
        with open(args.metrics_json, "w", encoding="utf-8") as f:
            json.dump(response.model_dump(mode="json"),
                      f, ensure_ascii=True, indent=2)

    print("=== Go/No-Go Scorecard ===")
    print(f"File:                 {args.file}")
    print(f"Closed trades:        {response.metrics.closed_trades}")
    print(f"Break-even trades:    {response.metrics.break_even_trades}")
    print(f"Win rate:             {response.metrics.win_rate:.2f}%")
    print(
        f"Realized PnL:         {response.metrics.realized_pnl:.6f} {args.base_currency}")
    print(
        f"Avg PnL per sell:     {response.metrics.avg_pnl:.6f} {args.base_currency}")
    if np.isinf(response.metrics.profit_factor):
        print("Profit factor:        inf")
    else:
        print(f"Profit factor:        {response.metrics.profit_factor:.4f}")
    print(
        f"Max DD (realized):    {response.metrics.max_drawdown_base:.6f} {args.base_currency}")
    print(f"Max DD (% of start):  {response.metrics.max_drawdown_pct:.2f}%")
    print(
        f"Recent PnL ({args.recent_trades_window}): {response.metrics.recent_realized_pnl:.6f} {args.base_currency}"
    )
    print(
        f"Recent win rate:      {response.metrics.recent_win_rate:.2f}%"
    )
    print(
        "CatBoost vs rules Δ:  "
        f"{response.metrics.catboost_vs_rules_pnl_delta:.6f} {args.base_currency} "
        f"(catboost={response.metrics.catboost_realized_pnl:.6f}, rules={response.metrics.rules_realized_pnl:.6f})"
    )
    print(f"VERDICT:              {response.verdict}")
    print("\nReason(s):")
    for r in response.reasons:
        print(f"- {r}")

    # Exit codes for automation
    # GO=0, HOLD=2, NO-GO=3
    if response.verdict == ScorecardVerdict.GO:
        raise SystemExit(0)
    if response.verdict == ScorecardVerdict.HOLD:
        raise SystemExit(2)
    raise SystemExit(3)


if __name__ == "__main__":
    main()
