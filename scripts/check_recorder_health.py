#!/usr/bin/env python3
"""Check that the public market recorder is still recording, read-only.

The recorder is the single data source for the dated training snapshots, and the
node it runs on carries no exporter, no Prometheus and no trading timers - the
``trading_market_data_*`` alert rules are inert there. This command is the
workstation-side replacement: it probes the recorder directory over read-only SSH
(or against a local read-only copy) and reports whether the recorder is writing,
whether every configured market is covered, and whether the disk can hold the
next snapshot.

It installs nothing on the recorder host, never writes to the recorder directory,
never restarts a unit and never contacts the exchange. Every remote file read is
bounded by ``tail``.

Exit codes are stable so a timer or wrapper can act on them:

* ``0`` the recorder is recording and every threshold held
* ``1`` at least one finding - the data behind the next snapshot is at risk
* ``2`` the probe itself failed, so the recorder could not be inspected
"""

from __future__ import annotations

import argparse
import json
import sys

from src.recorder_watch import (
    DEFAULT_DATA_DIR,
    DEFAULT_SYMBOLS,
    EXIT_CLEAN,
    EXIT_PROBE_FAILED,
    MAX_CANDLE_AGE_SECONDS,
    MAX_STATUS_AGE_SECONDS,
    MIN_DISK_FREE_BYTES,
    WatchResult,
    coverage_floor,
    marker_values,
    notify_requested,
    resolve_data_dir,
    resolve_report_path,
    resolve_ssh_target,
    watch_recorder,
    write_report_marker,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only freshness watch for the public market recorder.",
    )
    parser.add_argument(
        "--ssh-target",
        default=None,
        help="Recorder host, optionally with the trading account prefix "
        "(default: $TRADING_RECORDER_SSH_TARGET). Without a target the data "
        "directory is read locally instead.",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help=f"Recorder data directory to probe (default: "
        f"$TRADING_RECORDER_DATA_DIR, else {DEFAULT_DATA_DIR})",
    )
    parser.add_argument(
        "--symbol",
        action="append",
        dest="symbols",
        help="Expected market symbol; repeat for each recorded market "
        "(default: the recorder defaults)",
    )
    parser.add_argument(
        "--max-status-age-seconds",
        type=float,
        default=MAX_STATUS_AGE_SECONDS,
        help="Maximum age of the recorder status marker (default: %(default)s)",
    )
    parser.add_argument(
        "--max-candle-age-seconds",
        type=float,
        default=MAX_CANDLE_AGE_SECONDS,
        help="Maximum age of the newest candle row (default: %(default)s)",
    )
    parser.add_argument(
        "--min-rows-per-day",
        type=int,
        default=None,
        help="Minimum candle rows per full UTC day (default: 90%% of "
        "symbols x 1440)",
    )
    parser.add_argument(
        "--min-disk-free-bytes",
        type=int,
        default=MIN_DISK_FREE_BYTES,
        help="Minimum free bytes under the data directory (default: %(default)s)",
    )
    parser.add_argument(
        "--notify",
        action="store_true",
        help="Raise a local desktop notification when the watch reports a problem",
    )
    parser.add_argument(
        "--no-notify",
        action="store_true",
        help="Never notify, even when $TRADING_RECORDER_WATCH_NOTIFY is set",
    )
    parser.add_argument(
        "--report-file",
        default=None,
        help="Where to write the run summary marker (default: "
        "$TRADING_RECORDER_WATCH_REPORT)",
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


def symbols_for(args: argparse.Namespace) -> tuple[str, ...]:
    return tuple(args.symbols) if args.symbols else DEFAULT_SYMBOLS


def _as_int(value: str | None) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def print_summary(result: WatchResult, min_rows: int) -> None:
    values = result.values
    print(f"  source           : {result.source}")
    print(f"  recorder host    : {result.ssh_target or 'local filesystem'}")
    print(f"  data directory   : {result.data_dir}")
    print(f"  status marker    : "
          f"{values.get('recorder_status_age_seconds') or 'unknown'}s old")
    print(f"  newest candle    : "
          f"{values.get('candle_last_utc') or 'unknown'} "
          f"({values.get('candle_age_seconds') or '?'}s old)")
    print(f"  markets seen     : {values.get('symbols_recent', '0')} of "
          f"{values.get('symbols_expected', '0')}"
          f"{f' (stale: {values['symbols_stale']})' if values.get('symbols_stale') else ''}")
    print(f"  candles today    : {values.get('candle_rows_today', 'unknown')}")
    print(f"  candles yesterday: {values.get('candle_rows_yesterday', 'unknown')} "
          f"(floor {min_rows})")
    free = _as_int(values.get("disk_free_bytes"))
    shown = f"{free / 1024 / 1024 / 1024:.1f} GiB" if free is not None else "unknown"
    print(f"  disk free        : {shown}")
    if result.findings:
        print("  findings:")
        for finding in result.findings:
            print(f"    [{finding.code}] {finding.message}")
    else:
        print("  findings: none")
    if result.probe_error:
        print(f"  probe            : FAILED ({result.probe_error})")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    symbols = symbols_for(args)
    min_rows = (
        args.min_rows_per_day
        if args.min_rows_per_day is not None
        else coverage_floor(symbols)
    )
    try:
        ssh_target = resolve_ssh_target(args.ssh_target)
    except ValueError as exc:
        print(f"refusing to probe: {exc}", file=sys.stderr)
        return EXIT_PROBE_FAILED
    data_dir = resolve_data_dir(args.data_dir)

    result = watch_recorder(
        data_dir=data_dir,
        ssh_target=ssh_target,
        symbols=symbols,
        max_status_age=args.max_status_age_seconds,
        max_candle_age=args.max_candle_age_seconds,
        min_rows=min_rows,
        min_disk_free=args.min_disk_free_bytes,
        notify=should_notify(args),
    )

    values = marker_values(result)
    if args.json:
        print(json.dumps(values, sort_keys=True))
    else:
        print_summary(result, min_rows)

    if result.exit_code != EXIT_CLEAN:
        if result.probe_failed:
            print(
                f"The recorder could not be inspected over {result.source}: "
                f"{result.probe_error}. Until the probe works again the single "
                "data source for the next training snapshot is unmonitored.",
                file=sys.stderr,
            )
        else:
            print(
                "The market recorder is not recording as expected. Fix the "
                "findings above - a gap here becomes a gap in the next dated "
                "training snapshot.",
                file=sys.stderr,
            )

    report_path = report_path_for(args)
    if report_path and not write_report_marker(result, report_path):
        print(
            f"Recorder watch run summary could not be written to {report_path}",
            file=sys.stderr,
        )
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
