"""Dependency-light bounded tail readers."""

from __future__ import annotations

import os
from pathlib import Path


def read_tail_lines(path: str | Path, read_limit: int) -> list[str]:
    """Read complete lines from the bounded tail of a text file."""
    if read_limit <= 0:
        return []
    target = Path(path)
    try:
        with target.open("rb") as source:
            size = os.fstat(source.fileno()).st_size
            if size > read_limit:
                source.seek(-read_limit, os.SEEK_END)
                content = source.read(read_limit)
                first_newline = content.find(b"\n")
                if first_newline < 0:
                    return []
                content = content[first_newline + 1 :]
            else:
                source.seek(0)
                content = source.read(read_limit)
    except OSError:
        return []
    if content and not content.endswith(b"\n"):
        last_newline = content.rfind(b"\n")
        content = content[: last_newline + 1] if last_newline >= 0 else b""
    return content.decode("utf-8", errors="replace").splitlines()
