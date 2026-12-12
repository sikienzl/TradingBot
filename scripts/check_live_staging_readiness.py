#!/usr/bin/env python3
"""Read-only preflight for a live-trading staging rollout."""

from __future__ import annotations

import argparse
import json
import os
import sys

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from dotenv import load_dotenv

from src.live_staging_readiness import readiness_ready, run_staging_readiness


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    load_dotenv()

    checks = run_staging_readiness()
    ready = readiness_ready(checks)

    if args.json:
        print(json.dumps({
            "ready": ready,
            "checks": [check.to_dict() for check in checks],
        }, sort_keys=True))
    else:
        print("Live staging readiness:", "READY" if ready else "NOT READY")
        for check in checks:
            marker = "PASS" if check.passed else "FAIL"
            print(f"  [{marker}] {check.name}: {check.detail}")

    return 0 if ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
