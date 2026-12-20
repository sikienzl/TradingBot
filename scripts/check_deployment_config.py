#!/usr/bin/env python3
"""Reject machine-specific users and addresses in deployment configuration.

The address rule also covers Markdown documentation. This repository is
published, so a node address written in prose is the same disclosure as one
written in a unit file, and it goes stale the moment DHCP moves the node.

``--message-file`` and ``--commit-range`` apply the same idea to prose that is
not a tracked file: a commit message or a pull request description. Those are
checked for site-local addresses only, because a four-part dependency version
must not fail a build. ``--pr-title`` and ``--branch-name`` cover the two
shorter published strings that carry the same risk: a pull request title becomes
the subject of its merge commit, and a branch name is public on its own.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

IPV4_PATTERN = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
SERVICE_ACCOUNT_PATTERN = re.compile(r"^\s*(User|Group)\s*=\s*(\S+)\s*$")
SSH_TARGET_PATTERN = re.compile(r"(?<![\w./])([A-Za-z_][\w.-]*)@([A-Za-z0-9_.:-]+)")
ROOT_SERVICE = Path("deploy/node-exporter-textfile.service")

# Commit messages and pull request text are checked narrowly: these are the
# ranges a node address on a site network can come from. Free text also carries
# four-part version numbers, which must stay clean. Written as octet prefixes
# rather than dotted literals, because this file is itself address-checked.
# Each entry is (fixed leading octets, bounds for the next octet or None when
# that octet is unrestricted), so the /12 range keeps a bounded octet instead of
# a dotted literal.
PRIVATE_RANGES = (
    ((10,), None),
    ((169, 254), None),
    ((172,), (16, 31)),
    ((192, 168), None),
)

# Documentation ships with the repository, so it is address-checked too.
# Markdown is prose, and so are the release notes: ``release_notes/vX.txt`` is
# published verbatim as the notes asset of the GitHub Release. Other ``.txt``
# files are requirement lists, which legitimately carry dotted versions.
DOCUMENTATION_SUFFIXES = {".md"}
RELEASE_NOTES_DIRECTORY = "release_notes"


def is_deployment_file(path: Path) -> bool:
    return (
        path.parts[0] in {"deploy", "scripts"}
        or path.suffix == ".service"
        or (path.name.startswith(".env") and path.name.endswith(".example"))
        or path.name == "SERVER_README.md"
    )


def is_release_notes_file(path: Path) -> bool:
    """Return whether ``path`` is published as a GitHub Release notes asset."""
    return len(path.parts) > 1 and path.parts[0] == RELEASE_NOTES_DIRECTORY


def is_address_checked_file(path: Path) -> bool:
    """Return whether ``path`` may not name a non-loopback host address."""
    return (
        is_deployment_file(path)
        or path.suffix in DOCUMENTATION_SUFFIXES
        or is_release_notes_file(path)
    )


def _service_account_violations(path: Path, line_number: int, line: str) -> list[str]:
    match = SERVICE_ACCOUNT_PATTERN.match(line)
    if not match:
        return []
    directive, account = match.groups()
    allowed_account = (
        "root" if path == ROOT_SERVICE and directive == "User" else "trading"
    )
    if account == allowed_account:
        return []
    return [
        f"{line_number}: {directive} must be {allowed_account}, not {account}"
    ]


def _ssh_target_violations(line_number: int, line: str) -> list[str]:
    if line.lstrip().startswith("#"):
        return []
    violations = []
    for match in SSH_TARGET_PATTERN.finditer(line):
        username, _ = match.groups()
        if username != "trading":
            violations.append(
                f"{line_number}: SSH target must use trading, not {username}"
            )
    return violations


def _address_violations(line_number: int, line: str) -> list[str]:
    violations = []
    for match in IPV4_PATTERN.finditer(line):
        address = match.group()
        octets = [int(octet) for octet in address.split(".")]
        if any(octet > 255 for octet in octets):
            continue
        # 127/8 is loopback and 0.0.0.0 is a bind wildcard; neither names
        # a machine on the network, so neither identifies the deployment.
        if octets[0] in {127, 0}:
            continue
        violations.append(
            f"{line_number}: hard-coded non-loopback IPv4 address {address}"
        )
    return violations


def find_violations(path: Path, text: str) -> list[str]:
    check_addresses = is_address_checked_file(path)
    check_deployment = is_deployment_file(path)
    violations = []

    for line_number, line in enumerate(text.splitlines(), start=1):
        if check_deployment:
            violations.extend(_service_account_violations(path, line_number, line))
            violations.extend(_ssh_target_violations(line_number, line))
        if check_addresses:
            violations.extend(_address_violations(line_number, line))

    return violations


def _is_site_local_address(address: str) -> bool:
    octets = [int(octet) for octet in address.split(".")]
    if any(octet > 255 for octet in octets):
        return False
    for prefix, next_octet_bounds in PRIVATE_RANGES:
        if octets[: len(prefix)] != list(prefix):
            continue
        if next_octet_bounds is None:
            return True
        if len(octets) <= len(prefix):
            continue
        low, high = next_octet_bounds
        if low <= octets[len(prefix)] <= high:
            return True
    return False


def message_violations(text: str) -> list[str]:
    """Return findings for a commit message or pull request description."""
    violations = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        for match in IPV4_PATTERN.finditer(line):
            if _is_site_local_address(match.group()):
                violations.append(
                    f"{line_number}: name a node by hostname, not by address "
                    f"({match.group()})"
                )
    return violations


def _parse_commit_log(output: str) -> list[tuple[str, str]]:
    parts = output.split("\x00")
    return [(parts[i], parts[i + 1]) for i in range(0, len(parts) - 1, 2)]


def commit_messages(commit_range: str) -> list[tuple[str, str]]:
    """Return ``(sha, message)`` for every commit in ``commit_range``."""
    output = subprocess.run(
        ["git", "log", "--format=%H%x00%B%x00", commit_range],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return _parse_commit_log(output)


def staged_files() -> list[tuple[Path, str]]:
    names = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"],
        check=True,
        capture_output=True,
    ).stdout
    files = []
    for raw_path in names.split(b"\0"):
        if not raw_path:
            continue
        path = Path(raw_path.decode())
        if not is_address_checked_file(path):
            continue
        content = subprocess.run(
            ["git", "show", f":{path.as_posix()}"],
            check=True,
            capture_output=True,
        ).stdout.decode()
        files.append((path, content))
    return files


def tracked_files() -> list[tuple[Path, str]]:
    names = subprocess.run(
        ["git", "ls-files", "-z"],
        check=True,
        capture_output=True,
    ).stdout
    files = []
    for raw_path in names.split(b"\0"):
        if not raw_path:
            continue
        path = Path(raw_path.decode())
        if is_address_checked_file(path) and path.is_file():
            files.append((path, path.read_text(encoding="utf-8")))
    return files


def _check_files(files: list[tuple[Path, str]]) -> int:
    failures = 0
    for path, content in files:
        for violation in find_violations(path, content):
            print(f"{path}:{violation}", file=sys.stderr)
            failures += 1
    return failures


def _check_messages(
    message_files: list[str],
    commit_range: str | None,
    short_texts: list[tuple[str, str]],
) -> int:
    failures = 0
    for name in message_files:
        text = Path(name).read_text(encoding="utf-8")
        for violation in message_violations(text):
            print(f"{name}:{violation}", file=sys.stderr)
            failures += 1
    for label, text in short_texts:
        for violation in message_violations(text):
            print(f"{label}:{violation}", file=sys.stderr)
            failures += 1
    if commit_range is None:
        return failures
    for sha, message in commit_messages(commit_range):
        for violation in message_violations(message):
            print(f"commit {sha[:12]}:{violation}", file=sys.stderr)
            failures += 1
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--staged",
        action="store_true",
        help="inspect staged deployment files only (used by the Git hook)",
    )
    parser.add_argument(
        "--message-file",
        action="append",
        default=[],
        metavar="PATH",
        help="check a commit message or pull request text file (repeatable)",
    )
    parser.add_argument(
        "--commit-range",
        metavar="RANGE",
        help="check the commit messages of a git revision range",
    )
    parser.add_argument(
        "--pr-title",
        metavar="TITLE",
        help="check a pull request title, which becomes a merge commit subject",
    )
    parser.add_argument(
        "--branch-name",
        metavar="NAME",
        help="check a branch name, which is public on its own",
    )
    args = parser.parse_args(argv)

    short_texts = []
    if args.pr_title is not None:
        short_texts.append(("pull request title", args.pr_title))
    if args.branch_name is not None:
        short_texts.append(("branch name", args.branch_name))

    text_only = bool(args.message_file) or args.commit_range is not None or bool(
        short_texts
    )
    try:
        failures = 0
        if text_only:
            failures += _check_messages(
                args.message_file, args.commit_range, short_texts
            )
        if not text_only or args.staged:
            files = staged_files() if args.staged else tracked_files()
            failures += _check_files(files)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"Deployment configuration check failed: {exc}", file=sys.stderr)
        return 2

    if failures:
        print(
            "Use the trading service account and refer to nodes by hostname, "
            "configuring their addresses outside the repository.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
