"""Path helpers for cyt-client (stdlib only)."""

from __future__ import annotations

import os
from pathlib import Path

from cyt_client.compat import is_windows


def user_home() -> Path:
    """Return the user home directory, matching ``Path.expanduser()`` on every OS.

    Mirrors ``cyt.common.paths.user_home``: Windows resolves ``~`` from ``USERPROFILE``
    and ignores ``HOME`` (MSYS2/Cygwin or corporate ``HOME``), POSIX honors ``HOME`` first.
    """
    keys = ("USERPROFILE",) if is_windows() else ("HOME", "USERPROFILE")
    for key in keys:
        raw = os.environ.get(key)
        if raw:
            return Path(raw)
    return Path.home()


def expand_home_path(path: str) -> Path:
    """Expand a path that may start with ``~/`` using :func:`user_home`."""
    text = path.strip()
    if text.startswith("~/"):
        return user_home() / text[2:]
    return Path(text).expanduser()
