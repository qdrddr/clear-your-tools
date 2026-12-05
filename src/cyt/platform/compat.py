"""Runtime platform detection helpers (avoid mypy unreachable on sys.platform)."""

from __future__ import annotations

import sys
from typing import TextIO


def is_windows() -> bool:
    """Return True when running on Windows."""
    return sys.platform == "win32"


def is_linux() -> bool:
    """Return True when running on Linux."""
    return sys.platform == "linux"


def is_macos() -> bool:
    """Return True when running on macOS."""
    return sys.platform == "darwin"


def _is_utf8(stream: TextIO) -> bool:
    encoding = (getattr(stream, "encoding", None) or "").lower().replace("-", "").replace("_", "")
    return encoding in {"utf8", "utf8sig"}


def ensure_utf8_stdio() -> None:
    """Switch non-UTF-8 stdout/stderr to UTF-8 (``errors='replace'``).

    On Windows a pipe or file gets the ANSI code page (cp1252), so arrows, emoji or CJK in
    output raised ``UnicodeEncodeError``. Consoles and UTF-8 locales are left untouched.
    Never call this from the MCP stdio transport, which owns its binary-clean streams.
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
