#!/usr/bin/env python3
"""Publish a validated paired model release as a downloadable bundle.

A model release is built and promoted on the x86-64 worker, but it has to run on
the Raspberry Pi or a cluster node, and no release archive carries the model
itself (see ``src/model_provenance.py``). This script is the publishing side of
that gap: it takes one release from a ``--release-root`` tree, re-validates it
against the paired artifact contract, and writes a deterministic
``trading-model-<release-id>.tar.gz`` plus its SHA-256 sidecar to ``--output-dir``.

Deterministic means two builds of the same release produce the same checksum, so
an operator who already recorded a checksum can re-download the asset and prove
it is the same model. The bundle is the unit ``scripts/fetch_model_release.py``
installs on the target machine.

Nothing here trains or converts a model: it only republishes artifacts that
``scripts/manage_model_release.py promote`` already accepted.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

# The script runs from the repository root (the release tooling and the x86
# package both ship src/ next to scripts/), but make the import work when the
# script is invoked directly as well.
_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from src.model_release_bundle import checksum_name, pack_release


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--release-root",
        type=Path,
        required=True,
        help="Release root containing releases/<release-id>",
    )
    parser.add_argument(
        "--release-id",
        required=True,
        help="ID of the validated release to publish",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Directory to write the bundle and its checksum sidecar into",
    )
    args = parser.parse_args()

    try:
        archive = pack_release(args.release_root, args.release_id, args.output_dir)
    except (OSError, TypeError, ValueError) as exc:
        # A release that cannot be inspected must not look publishable: the
        # bundle is what other machines trust, so validation is the gate here.
        print(f"Model release cannot be published: {exc}", file=sys.stderr)
        return 1
    print(f"Model bundle: {archive}")
    print(f"Checksum file: {archive.parent / checksum_name(args.release_id)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
