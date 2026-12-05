"""Path formatting helpers."""

from __future__ import annotations

import os
from pathlib import Path

from cyt.platform.compat import is_windows

__all__ = [
    "expand_home_path",
    "is_default_user_cyt_db",
    "is_ephemeral_workspace_path",
    "shorten_home_path",
    "user_home",
]

_EPHEMERAL_WORKSPACE_MARKERS = (
    "/pytest-of-",
    "/t/pytest-",
    "/tmp/pytest-",
    "/temp/pytest-",
    "/private/var/folders/",
    "/var/folders/",
)


def is_ephemeral_workspace_path(path: str | Path) -> bool:
    """True for pytest temp dirs and macOS ``/var/folders`` scratch paths."""
    text = str(path).replace("\\", "/")
    return any(marker in text for marker in _EPHEMERAL_WORKSPACE_MARKERS)


def is_default_user_cyt_db(db_path: str | Path, filename: str) -> bool:
    """True when *db_path* resolves to ``~/.config/cyt/<filename>``."""
    try:
        resolved = Path(db_path).expanduser().resolve()
        expected = (Path("~/.config/cyt").expanduser() / filename).resolve()
    except OSError:
        return False
    return resolved == expected


def user_home() -> Path:
    """Return the user home directory, matching ``Path.expanduser()`` on every OS.

    Windows resolves ``~`` from ``USERPROFILE`` and ignores ``HOME`` (an MSYS2/Cygwin or
    corporate ``HOME`` often points elsewhere), so ``HOME`` is honored first only on POSIX.
    Otherwise CYT state would be split between two trees.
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


def _normalize_windows_path(path: Path) -> Path:
    if not is_windows():
        return path.resolve()
    import ctypes

    buffer = ctypes.create_unicode_buffer(32768)
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return path.resolve()
    get_long_path_name = windll.kernel32.GetLongPathNameW
    if get_long_path_name(str(path), buffer, len(buffer)):
        return Path(buffer.value)
    return path.resolve()


def shorten_home_path(path: str) -> str:
    """Return ``path`` with the user home directory replaced by ``~``."""
    expanded = Path(path).expanduser()
    home = user_home()
    expanded_norm = _normalize_windows_path(expanded)
    home_norm = _normalize_windows_path(home)
    try:
        rel = expanded_norm.relative_to(home_norm)
        return f"~/{rel.as_posix()}"
    except (OSError, ValueError):
        pass
    return str(expanded)
