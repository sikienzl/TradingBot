#!/usr/bin/env python3
"""Generate a read-only daily market and cluster readiness report."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from src.daily_readiness import build_daily_readiness


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON")
    parser.add_argument("--output-json", type=Path, default=None)
    parser.add_argument("--output-txt", type=Path, default=None)
    return parser


def _text(report: dict[str, Any]) -> str:
    lines = [
        "Daily Trading Readiness",
        f"Generated: {report['generated_at_utc']}",
        f"Target date: {report['target_date']}",
        f"Status: {'READY' if report['ready'] else 'NOT READY'}",
        "",
    ]
    for item in report["items"]:
        marker = "PASS" if item["passed"] else "FAIL"
        lines.append(f"[{marker}] {item['name']}: {item['detail']}")
    market = report["market"]
    lines.extend([
        "",
        f"Market data present: {'yes' if market['present'] else 'no'}",
        f"Market data fresh: {'yes' if market['fresh'] else 'no'}",
        f"Missing candle minutes: {market.get('gap_minutes', 0)}",
        f"Collection days: {market.get('collection_days', 0.0)}",
    ])
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    report = build_daily_readiness(now=datetime.now(UTC))
    text = _text(report)

    if args.output_json:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if args.output_txt:
        args.output_txt.parent.mkdir(parents=True, exist_ok=True)
        args.output_txt.write_text(text, encoding="utf-8")

    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        print(text, end="")
    return 0 if report["ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
