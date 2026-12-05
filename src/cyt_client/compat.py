"""Runtime platform detection for cyt-client (stdlib only)."""

from __future__ import annotations

import sys
from typing import TextIO


def is_windows() -> bool:
    """Return True when running on Windows."""
    return sys.platform == "win32"


def _is_utf8(stream: TextIO) -> bool:
    encoding = (getattr(stream, "encoding", None) or "").lower().replace("-", "").replace("_", "")
    return encoding in {"utf8", "utf8sig"}


def ensure_utf8_stdio() -> None:
    """Switch non-UTF-8 stdout/stderr to UTF-8 (``errors='replace'``).

    Mirrors :func:`cyt.platform.compat.ensure_utf8_stdio` without importing ``cyt``.
    On Windows a pipe gets the ANSI code page (cp1252); consoles and UTF-8 locales are
    left untouched.
    """
    for stream in (sys.stdout, sys.stderr):
        if stream is None or _is_utf8(stream):
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue
