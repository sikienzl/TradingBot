"""Build and verify an immutable training snapshot in one guarded workflow."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import pandas as pd

from scripts.audit_public_market_data import audit_market_data
from scripts.audit_training_data import audit_training_data
from scripts.create_training_snapshot import create_training_snapshot


def build_training_snapshot(
    data_path: Path,
    output_dir: Path,
    *,
    cutoff: str,
    market_data_dir: Path | None = None,
    allow_overwrite: bool = False,
    require_market_audit_ok: bool = True,
) -> dict[str, Any]:
    """Audit, snapshot, and re-audit training data as a single workflow."""
    market_audit: dict[str, Any] | None = None
    if market_data_dir is not None:
        market_audit = audit_market_data(market_data_dir)
        if require_market_audit_ok and market_audit["status"] == "error":
            raise ValueError("public market data audit failed; snapshot not created")

    manifest = create_training_snapshot(
        data_path,
        output_dir,
        cutoff=cutoff,
        allow_overwrite=allow_overwrite,
    )

    snapshot_audit = audit_training_data(
        output_dir / "training_data.csv",
        cutoff=cutoff,
    )
    result: dict[str, Any] = {
        "read_only": False,
        "status": "ok" if snapshot_audit["status"] == "ok" else "error",
        "manifest": manifest,
        "snapshot_audit": snapshot_audit,
    }
    if market_audit is not None:
        result["market_audit"] = market_audit
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-path", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--cutoff", required=True, help="Inclusive ISO-8601 cutoff")
    parser.add_argument("--market-data-dir", type=Path)
    parser.add_argument("--allow-overwrite", action="store_true")
    parser.add_argument(
        "--allow-market-audit-error",
        action="store_true",
        help="Create the snapshot even when public recorder audit returns errors",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = build_training_snapshot(
            args.data_path,
            args.output_dir,
            cutoff=args.cutoff,
            market_data_dir=args.market_data_dir,
            allow_overwrite=args.allow_overwrite,
            require_market_audit_ok=not args.allow_market_audit_error,
        )
    except (OSError, ValueError, pd.errors.ParserError) as exc:
        print(f"training snapshot workflow failed: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
