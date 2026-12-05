"""Atomic file replacement that tolerates Windows sharing violations."""

from __future__ import annotations

import os
import time
import uuid
from pathlib import Path

__all__ = ["atomic_write_text", "replace_with_retry", "unlink_with_retry"]

_REPLACE_ATTEMPTS = 8
_REPLACE_BASE_DELAY = 0.02


def replace_with_retry(source: Path, destination: Path) -> None:
    """``os.replace`` with retries.

    On Windows the rename fails with ``PermissionError`` (WinError 5 / 32) while another
    process or thread has the destination open, even just for reading. Such readers hold the
    file for milliseconds, so a short backoff is enough; POSIX never takes this path.
    """
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if attempt == _REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(_REPLACE_BASE_DELAY * (2**attempt))


def unlink_with_retry(path: Path) -> None:
    """Delete *path* if it exists, retrying Windows sharing violations like ``replace_with_retry``."""
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            if attempt == _REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(_REPLACE_BASE_DELAY * (2**attempt))


def atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    """Write *text* to *path* through a unique temp file in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        # newline="" keeps the text byte-for-byte: no LF -> CRLF translation on Windows.
        with open(tmp, "w", encoding=encoding, newline="") as handle:
            handle.write(text)
        replace_with_retry(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
