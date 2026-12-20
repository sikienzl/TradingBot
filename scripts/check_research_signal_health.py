#!/usr/bin/env python3
"""Check that the research/news signal is fresh, read-only.

The external-influence path in this repository is only as good as the file the
bot reads: ``scripts/fetch_research_signal.py`` writes the canonical signal and
appends every scored headline to an append-only news store. Nothing in the
inspected deployments runs that fetcher, so the only signal on disk was a Fear &
Greed snapshot months old and the news store did not exist - and because
``src.news_veto`` fails closed, that state blocks every BUY as soon as the veto
is switched on.

This command is the workstation-side watch, mirroring
``scripts/check_recorder_health.py``: it probes the signal and the news store
over read-only SSH (or against a local checkout) and reports whether the fetcher
is producing, whether the payload is well formed, and whether the news history a
backtest needs is actually growing.

It installs nothing on the probed host, never writes there, never restarts a unit
and never contacts a provider API - reading must not depend on the component
whose freshness is in question. Every remote file read is bounded by
``head``/``tail``.

Exit codes are stable so a timer or wrapper can act on them:

* ``0`` the signal is fresh, well formed, and the news store is accumulating
* ``1`` at least one finding - the external-influence input is not usable
* ``2`` the probe itself failed, so the signal could not be inspected
"""

from __future__ import annotations

import argparse
import json
import sys

from src.research_watch import (
    DEFAULT_NEWS_STORE_PATH,
    DEFAULT_SIGNAL_PATH,
    EXIT_CLEAN,
    EXIT_PROBE_FAILED,
    MAX_SIGNAL_AGE_SECONDS,
    MAX_STORE_AGE_SECONDS,
    MIN_DISK_FREE_BYTES,
    MIN_STORE_RECORDS,
    WatchResult,
    marker_values,
    notify_requested,
    resolve_news_store_path,
    resolve_report_path,
    resolve_signal_path,
    resolve_ssh_target,
    watch_research_signal,
    write_report_marker,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only freshness watch for the research/news signal.",
    )
    parser.add_argument(
        "--ssh-target",
        default=None,
        help="Deployment host, optionally with the trading account prefix "
        "(default: $TRADING_RESEARCH_SSH_TARGET). Without a target the paths "
        "are read locally instead.",
    )
    parser.add_argument(
        "--signal-path",
        default=None,
        help="Canonical research signal JSON to probe (default: "
        f"$TRADING_RESEARCH_SIGNAL_PATH, else {DEFAULT_SIGNAL_PATH})",
    )
    parser.add_argument(
        "--news-store",
        default=None,
        help="Append-only news item store to probe (default: "
        f"$TRADING_RESEARCH_NEWS_STORE_PATH, else {DEFAULT_NEWS_STORE_PATH})",
    )
    parser.add_argument(
        "--max-signal-age-seconds",
        type=float,
        default=MAX_SIGNAL_AGE_SECONDS,
        help="Maximum age of the signal timestamp_utc (default: %(default)s)",
    )
    parser.add_argument(
        "--max-store-age-seconds",
        type=float,
        default=MAX_STORE_AGE_SECONDS,
        help="Maximum age of the newest news record (default: %(default)s)",
    )
    parser.add_argument(
        "--min-store-records",
        type=int,
        default=MIN_STORE_RECORDS,
        help="Minimum records the news store must hold (default: %(default)s)",
    )
    parser.add_argument(
        "--min-disk-free-bytes",
        type=int,
        default=MIN_DISK_FREE_BYTES,
        help="Minimum free bytes in the signal directory (default: %(default)s)",
    )
    parser.add_argument(
        "--notify",
        action="store_true",
        help="Raise a local desktop notification when the watch reports a problem",
    )
    parser.add_argument(
        "--no-notify",
        action="store_true",
        help="Never notify, even when $TRADING_RESEARCH_WATCH_NOTIFY is set",
    )
    parser.add_argument(
        "--report-file",
        default=None,
        help="Where to write the run summary marker (default: "
        "$TRADING_RESEARCH_WATCH_REPORT)",
    )
    parser.add_argument(
        "--no-report",
        action="store_true",
        help="Do not write a run summary marker",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the marker values as JSON instead of a human summary",
    )
    return parser


def should_notify(args: argparse.Namespace) -> bool:
    """``--notify`` opts in, ``--no-notify`` wins over the environment setting."""
    if args.no_notify:
        return False
    return bool(args.notify or notify_requested())


def report_path_for(args: argparse.Namespace) -> str:
    if args.no_report:
        return ""
    if args.report_file is not None:
        return args.report_file
    return resolve_report_path()


def _as_int(value: str | None) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _as_hours(value: str | None) -> str:
    try:
        return f"{float(str(value).strip()) / 3600.0:.1f}h"
    except (TypeError, ValueError):
        return "unknown"


def print_summary(result: WatchResult) -> None:
    values = result.values
    print(f"  source        : {result.source}")
    print(f"  research host : {result.ssh_target or 'local filesystem'}")
    print(f"  signal file   : {result.signal_path}")
    present = values.get("signal_present") == "1"
    print(f"  signal        : "
          f"{'present' if present else 'MISSING'}"
          f"{f', {values.get('signal_bytes')} bytes' if present else ''}")
    if present:
        print(f"  signal age    : "
              f"{_as_hours(values.get('signal_age_seconds'))} "
              f"(timestamp {values.get('signal_timestamp_utc') or 'unusable'})")
        print(f"  signal values : sentiment="
              f"{values.get('signal_sentiment_score') or '?'} "
              f"confidence={values.get('signal_confidence') or '?'} "
              f"risk={values.get('signal_risk_score') or '?'} "
              f"regime={values.get('signal_market_regime') or '?'}")
    store_present = values.get("news_store_present") == "1"
    print(f"  news store    : {result.news_store_path}")
    print(f"  news records  : "
          f"{values.get('news_store_records') if store_present else 'MISSING'}")
    if store_present:
        print(f"  newest record : "
              f"{values.get('news_store_newest_fetched_at') or 'unusable'} "
              f"({_as_hours(values.get('news_store_age_seconds'))} ago)")
    free = _as_int(values.get("disk_free_bytes"))
    shown = f"{free / 1024 / 1024 / 1024:.1f} GiB" if free is not None else "unknown"
    print(f"  disk free     : {shown}")
    if result.findings:
        print("  findings:")
        for finding in result.findings:
            print(f"    [{finding.code}] {finding.message}")
    else:
        print("  findings: none")
    if result.probe_error:
        print(f"  probe         : FAILED ({result.probe_error})")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        ssh_target = resolve_ssh_target(args.ssh_target)
    except ValueError as exc:
        print(f"refusing to probe: {exc}", file=sys.stderr)
        return EXIT_PROBE_FAILED
    signal_path = resolve_signal_path(args.signal_path)
    news_store_path = resolve_news_store_path(args.news_store)

    result = watch_research_signal(
        signal_path=signal_path,
        news_store_path=news_store_path,
        ssh_target=ssh_target,
        max_signal_age=args.max_signal_age_seconds,
        max_store_age=args.max_store_age_seconds,
        min_records=args.min_store_records,
        min_disk_free=args.min_disk_free_bytes,
        notify=should_notify(args),
    )

    values = marker_values(result)
    if args.json:
        print(json.dumps(values, sort_keys=True))
    else:
        print_summary(result)

    if result.exit_code != EXIT_CLEAN:
        if result.probe_failed:
            print(
                f"The research signal could not be inspected over "
                f"{result.source}: {result.probe_error}. Until the probe works "
                "again the external-influence input is unmonitored.",
                file=sys.stderr,
            )
        else:
            print(
                "The research signal is not usable as configured. Fix the "
                "findings above - a stale signal is rejected by the bot and an "
                "empty news store makes the news veto block every BUY.",
                file=sys.stderr,
            )

    report_path = report_path_for(args)
    if report_path and not write_report_marker(result, report_path):
        print(
            f"Research watch run summary could not be written to {report_path}",
            file=sys.stderr,
        )
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
