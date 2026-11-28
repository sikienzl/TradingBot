#!/usr/bin/env python3
"""Verify the alert relay configuration and, optionally, real delivery.

The relay forwards Alertmanager to a private HTTPS receiver whose credential
lives only on the host, so nothing in the repository can prove the alerting path
works. This command is the host-side check: it reads the relay environment file
and the Alertmanager config read-only, reports every configuration finding, and
with ``--probe`` posts one obviously-synthetic test alert through the loopback
relay so an operator can confirm the receiver actually accepted it.

It never writes to the relay configuration, never restarts a unit, never touches
the exchange and never places an order. The probe is opt-in because it is a real
notification.

Exit codes are stable so a systemd timer or a wrapper can act on them:

* ``0`` configuration is coherent; with ``--probe`` the receiver accepted it
* ``1`` at least one configuration finding - fix it before trusting alerts
* ``2`` configuration is coherent but the relay rejected the test alert
"""

from __future__ import annotations

import argparse
import json
import sys
from urllib.request import urlopen

from src.alert_relay_preflight import (
    EXIT_CLEAN,
    EXIT_DELIVERY_FAILED,
    EXPECTED_MODE,
    EXPECTED_OWNER,
    PreflightResult,
    marker_values,
    probe_requested,
    relay_endpoint,
    resolve_report_path,
    run_preflight,
    write_report_marker,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check the alert relay configuration and optional delivery.",
    )
    parser.add_argument(
        "--env-file",
        default=None,
        help="Relay environment file to check (default: "
        "$TRADING_ALERT_RELAY_ENV_FILE, else /etc/trading-alert-relay.env)",
    )
    parser.add_argument(
        "--alertmanager-file",
        default=None,
        help="Alertmanager config to check (default: "
        "$TRADING_ALERTMANAGER_CONFIG, else /etc/alertmanager/alertmanager.yml)",
    )
    parser.add_argument(
        "--probe",
        action="store_true",
        help="POST one synthetic test alert through the loopback relay. Only "
        "reached when every static check passed, and it is a real notification",
    )
    parser.add_argument(
        "--no-probe",
        action="store_true",
        help="Never probe, even when $TRADING_ALERT_RELAY_PREFLIGHT_PROBE is set",
    )
    parser.add_argument(
        "--report-file",
        default=None,
        help="Where to write the run summary marker (default: "
        "$TRADING_ALERT_RELAY_PREFLIGHT_REPORT)",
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
    parser.add_argument(
        "--expect-owner",
        default=EXPECTED_OWNER,
        help="Expected owner:group of the relay environment file "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--expect-mode",
        default=f"{EXPECTED_MODE:04o}",
        help="Expected octal mode of the relay environment file "
        "(default: %(default)s)",
    )
    return parser


def print_summary(result: PreflightResult) -> None:
    print(f"  relay env file   : {result.env_file}")
    print(f"    owner / mode   : {result.owner or 'unreadable'} / "
          f"{f'{result.mode:04o}' if result.mode else 'unreadable'}")
    print(f"    webhook URL    : "
          f"{'configured' if result.webhook_url else 'MISSING'}")
    print(f"    relay endpoint : {relay_endpoint(result.relay_port)}")
    print(f"  alertmanager     : {result.alertmanager_file}")
    print(f"    receiver URLs  : "
          f"{', '.join(result.alertmanager_urls) if result.alertmanager_urls else 'none'}")
    print(f"    send_resolved  : "
          f"{'true' if result.send_resolved else 'not true'}")
    if result.findings:
        print("  findings:")
        for finding in result.findings:
            print(f"    [{finding.code}] {finding.message}")
    else:
        print("  findings: none")
    if result.probe_attempted:
        if result.probe_error:
            print(f"  probe            : FAILED ({result.probe_error})")
        else:
            print(f"  probe            : accepted (HTTP {result.probe_status})")
    else:
        print("  probe            : not attempted "
              "(pass --probe to verify delivery end to end)")


def should_probe(args: argparse.Namespace) -> bool:
    """``--probe`` opts in, ``--no-probe`` wins over the environment setting."""
    if args.no_probe:
        return False
    return bool(args.probe or probe_requested())


def report_path_for(args: argparse.Namespace) -> str:
    if args.no_report:
        return ""
    if args.report_file is not None:
        return args.report_file
    return resolve_report_path()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    result = run_preflight(
        env_file=args.env_file,
        alertmanager_file=args.alertmanager_file,
        probe=should_probe(args),
        expected_owner=args.expect_owner,
        expected_mode=int(args.expect_mode, 8),
        post=urlopen,
    )

    values = marker_values(result)
    if args.json:
        print(json.dumps(values, sort_keys=True))
    else:
        print_summary(result)

    if result.exit_code != EXIT_CLEAN:
        if result.exit_code == EXIT_DELIVERY_FAILED:
            print(
                "The relay is configured but rejected the test alert: the "
                "private receiver behind it is not reachable or not accepting "
                "the payload. Alerts will not be delivered.",
                file=sys.stderr,
            )
        else:
            print(
                "Alert delivery is not configured correctly. Fix the findings "
                "above; until then no Alertmanager notification can reach the "
                "receiver.",
                file=sys.stderr,
            )

    report_path = report_path_for(args)
    if report_path and not write_report_marker(report_path, values):
        print(
            f"Preflight run summary could not be written to {report_path}",
            file=sys.stderr,
        )
        return EXIT_DELIVERY_FAILED if result.exit_code == EXIT_CLEAN else result.exit_code
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
