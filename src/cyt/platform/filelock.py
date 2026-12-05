"""Cross-platform advisory file locking (debug JSON append, daemon and registry locks)."""

from __future__ import annotations

import errno
import importlib
import os
import time
from collections.abc import Generator
from contextlib import contextmanager
from types import ModuleType

from cyt.platform.compat import is_windows

# ``msvcrt.locking`` locks bytes starting at the current file position, so the position must
# be pinned or two openers lock different bytes. Windows byte-range locks are mandatory: a
# fixed offset far past any real content keeps the file readable and writable while locked.
_WIN_LOCK_OFFSET = 0x7FFF0000
_LOCK_POLL_SECONDS = 0.05
_WIN_LOCK_BUSY_ERRNOS = frozenset({errno.EACCES, errno.EDEADLK})


def _msvcrt() -> ModuleType:
    return importlib.import_module("msvcrt")


def _fcntl() -> ModuleType:
    return importlib.import_module("fcntl")


def _win_lock(fd: int, mode: int, length: int = 1) -> None:
    """Lock or unlock the fixed lock byte of *fd*, preserving the file position."""
    position = os.lseek(fd, 0, os.SEEK_CUR)
    os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
    try:
        _msvcrt().locking(fd, mode, length)
    finally:
        os.lseek(fd, position, os.SEEK_SET)


def _try_lock(fd: int) -> bool:
    if is_windows():
        try:
            _win_lock(fd, _msvcrt().LK_NBLCK)
        except OSError as exc:
            if exc.errno in _WIN_LOCK_BUSY_ERRNOS:
                return False
            raise
        return True

    try:
        fcntl = _fcntl()
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def acquire_exclusive_file_lock(fd: int, *, timeout: float | None = None) -> None:
    """Block until *fd* is exclusively locked; raise ``TimeoutError`` after *timeout* seconds."""
    if timeout is None and not is_windows():
        fcntl = _fcntl()
        fcntl.flock(fd, fcntl.LOCK_EX)
        return
    # Windows has no blocking primitive here: ``LK_LOCK`` gives up with ``OSError`` after
    # ten one-second attempts, so poll the non-blocking lock instead.
    deadline = None if timeout is None else time.monotonic() + timeout
    while not _try_lock(fd):
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError(f"timed out after {timeout:g}s waiting for file lock")
        time.sleep(_LOCK_POLL_SECONDS)


@contextmanager
def exclusive_file_lock(fd: int, *, timeout: float | None = None) -> Generator[None]:
    """Take an exclusive lock on an open file descriptor.

    Blocks until the lock is free. With *timeout* (seconds), raise ``TimeoutError`` instead
    of waiting longer.
    """
    acquire_exclusive_file_lock(fd, timeout=timeout)
    try:
        yield
    finally:
        release_exclusive_file_lock(fd)


def release_exclusive_file_lock(fd: int) -> None:
    """Release an exclusive lock held on *fd*."""
    if is_windows():
        _win_lock(fd, _msvcrt().LK_UNLCK)
        return

    fcntl = _fcntl()
    fcntl.flock(fd, fcntl.LOCK_UN)


def try_exclusive_file_lock(fd: int) -> bool:
    """Try to take an exclusive lock without blocking."""
    try:
        return _try_lock(fd)
    except OSError:
        return False
