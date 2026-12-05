"""Owner-only file writes for secrets and debug dumps (no third-party imports)."""

from __future__ import annotations

import os
import uuid
from pathlib import Path

from cyt.platform.atomic import replace_with_retry

__all__ = ["PRIVATE_DIR_MODE", "PRIVATE_FILE_MODE", "open_private_append", "write_private_text"]

PRIVATE_FILE_MODE = 0o600
PRIVATE_DIR_MODE = 0o700


def _ensure_parent(path: Path) -> None:
    # The mode only applies to a directory created here; an existing one is left alone.
    path.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)


def write_private_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    """Atomically replace *path* with *text*; the file is never readable by other users.

    The temp file is created ``0600`` before any byte is written, so there is no window in
    which the content is exposed, and a failed write leaves the previous file intact. On
    Windows the mode bits carry no ACL meaning: the file inherits the ACL of its directory,
    which is owner-only under the user profile.
    """
    _ensure_parent(path)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(tmp, flags, PRIVATE_FILE_MODE)
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode(encoding))
            handle.flush()
            os.fsync(handle.fileno())
        replace_with_retry(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def open_private_append(path: Path) -> int:
    """Return a file descriptor appending to *path*, created ``0600`` when missing."""
    _ensure_parent(path)
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
    return os.open(path, flags, PRIVATE_FILE_MODE)
