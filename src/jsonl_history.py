"""Shared bounded JSONL history operations."""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

TAIL_CHUNK_BYTES = 65536
MAX_TAIL_BYTES = 1_048_576


def iter_tail_lines(path: str | Path, limit: int) -> list[bytes]:
    """Read at most ``limit`` trailing lines in a bounded byte window."""
    if limit <= 0:
        return []
    try:
        with Path(path).open("rb") as raw:
            raw.seek(0, os.SEEK_END)
            position = raw.tell()
            if position == 0:
                return []
            collected: list[bytes] = []
            partial = b""
            scanned = 0
            while position > 0 and len(collected) < limit and scanned < MAX_TAIL_BYTES:
                step = min(TAIL_CHUNK_BYTES, position)
                position -= step
                raw.seek(position)
                block = raw.read(step) + partial
                scanned += step
                parts = block.split(b"\n")
                partial = parts[0]
                collected[0:0] = [part for part in parts[1:] if part.strip()]
            if position == 0 and partial:
                collected.insert(0, partial)
            return collected[-limit:]
    except OSError:
        return []


def iter_records(lines: Iterable[bytes | str]) -> Iterator[dict[str, Any]]:
    for line in lines:
        if isinstance(line, bytes):
            line = line.decode("utf-8", errors="replace")
        if not line or not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("record_id"):
            yield record


def ensure_trailing_newline(path: str | Path) -> bool:
    target = Path(path)
    try:
        with target.open("rb") as raw:
            raw.seek(0, os.SEEK_END)
            if raw.tell() == 0:
                return False
            raw.seek(-1, os.SEEK_END)
            if raw.read(1) == b"\n":
                return False
    except OSError:
        return False
    try:
        with target.open("a", encoding="utf-8") as handle:
            handle.write("\n")
    except OSError:
        return False
    return True


def append_jsonl_record(path: str, record: dict[str, Any], *, dedupe_window: int) -> str:
    if not path:
        return "disabled"
    try:
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        with open(path, "a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                ensure_trailing_newline(path)
                known = {
                    str(existing.get("record_id"))
                    for existing in iter_records(iter_tail_lines(path, dedupe_window))
                }
                record_id = str(record["record_id"])
                if record_id in known:
                    return "duplicate"
                handle.write(json.dumps(record, sort_keys=True, ensure_ascii=True))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except (OSError, KeyError):
        return "error"
    return "appended"
