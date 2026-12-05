"""Cross-platform behaviour of ``cyt.platform.filelock`` (real locks and mocked platforms)."""

from __future__ import annotations

import errno
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from cyt.platform import filelock

_SRC_DIR = Path(__file__).resolve().parents[2]

# Holds the lock in another process until its stdin is closed.
_HOLDER_SCRIPT = """
import sys
from cyt.platform.filelock import try_exclusive_file_lock

with open(sys.argv[1], "a+", encoding="utf-8") as handle:
    if not try_exclusive_file_lock(handle.fileno()):
        print("busy", flush=True)
        sys.exit(3)
    handle.seek(0)
    handle.truncate(0)
    handle.write(sys.argv[2])
    handle.flush()
    print("locked", flush=True)
    sys.stdin.read()
"""


def _child_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(_SRC_DIR)
    env["PYTHONUTF8"] = "1"
    return env


def _spawn_holder(lock_path: Path, content: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", _HOLDER_SCRIPT, str(lock_path), content],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        env=_child_env(),
    )


def _release_holder(holder: subprocess.Popen[str]) -> None:
    holder.communicate(timeout=20)


def test_second_process_cannot_take_lock_after_holder_rewrote_file(tmp_path: Path) -> None:
    """The holder changes the file length; a later ``a+`` opener must still be excluded.

    On Windows the old code locked the byte at end-of-file, so every opener locked a
    different byte once the holder had written its PID.
    """
    lock_path = tmp_path / "daemon.lock"
    lock_path.write_text("1234\n", encoding="utf-8")
    holder = _spawn_holder(lock_path, "1234567\n")
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "locked"

        with lock_path.open("a+", encoding="utf-8") as handle:
            assert filelock.try_exclusive_file_lock(handle.fileno()) is False
        # A locked file stays readable (Windows byte-range locks are mandatory).
        assert lock_path.read_text(encoding="utf-8").strip() == "1234567"

        second = _spawn_holder(lock_path, "9\n")
        out, _ = second.communicate(timeout=20)
        assert out.strip() == "busy"
        assert second.returncode == 3
    finally:
        _release_holder(holder)

    with lock_path.open("a+", encoding="utf-8") as handle:
        assert filelock.try_exclusive_file_lock(handle.fileno()) is True
        filelock.release_exclusive_file_lock(handle.fileno())


def test_lock_is_independent_of_file_position_and_release_works(tmp_path: Path) -> None:
    lock_path = tmp_path / "x.lock"
    with (
        lock_path.open("a+", encoding="utf-8") as first,
        lock_path.open("a+", encoding="utf-8") as second,
    ):
        assert filelock.try_exclusive_file_lock(first.fileno()) is True
        first.write("holder with a long line\n")
        first.flush()
        position = os.lseek(first.fileno(), 0, os.SEEK_CUR)
        assert filelock.try_exclusive_file_lock(second.fileno()) is False

        # Release after the position moved: it must unlock the byte that was locked.
        filelock.release_exclusive_file_lock(first.fileno())
        assert os.lseek(first.fileno(), 0, os.SEEK_CUR) == position
        assert filelock.try_exclusive_file_lock(second.fileno()) is True
        filelock.release_exclusive_file_lock(second.fileno())


def test_exclusive_file_lock_blocks_until_released_then_acquires(tmp_path: Path) -> None:
    lock_path = tmp_path / "x.lock"
    holder = _spawn_holder(lock_path, "h\n")
    assert holder.stdout is not None
    assert holder.stdout.readline().strip() == "locked"
    try:
        with lock_path.open("a+", encoding="utf-8") as handle:
            with pytest.raises(TimeoutError):
                with filelock.exclusive_file_lock(handle.fileno(), timeout=0.3):
                    pytest.fail("lock is held by another process")
    finally:
        _release_holder(holder)

    with lock_path.open("a+", encoding="utf-8") as handle:
        with filelock.exclusive_file_lock(handle.fileno(), timeout=5.0):
            with lock_path.open("a+", encoding="utf-8") as other:
                assert filelock.try_exclusive_file_lock(other.fileno()) is False
        with lock_path.open("a+", encoding="utf-8") as other:
            assert filelock.try_exclusive_file_lock(other.fileno()) is True
            filelock.release_exclusive_file_lock(other.fileno())


class _FakeMsvcrt:
    LK_UNLCK = 0
    LK_LOCK = 1
    LK_NBLCK = 2

    def __init__(self, *, busy_attempts: int, busy_errno: int = errno.EACCES) -> None:
        self.busy_attempts = busy_attempts
        self.busy_errno = busy_errno
        self.calls: list[tuple[int, int, int]] = []

    def locking(self, fd: int, mode: int, length: int) -> None:
        self.calls.append((mode, os.lseek(fd, 0, os.SEEK_CUR), length))
        if mode == self.LK_NBLCK and self.busy_attempts > 0:
            self.busy_attempts -= 1
            raise OSError(self.busy_errno, "lock violation")


def _patch_windows(monkeypatch: pytest.MonkeyPatch, fake: _FakeMsvcrt) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(filelock, "_msvcrt", lambda: fake)
    monkeypatch.setattr("cyt.platform.filelock.time.sleep", sleeps.append)
    return sleeps


def test_windows_blocking_lock_outlasts_ten_failed_attempts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``LK_LOCK`` raises after ~10s of contention; the lock must keep waiting instead."""
    fake = _FakeMsvcrt(busy_attempts=25)
    sleeps = _patch_windows(monkeypatch, fake)
    path = tmp_path / "debug.lock"
    with path.open("a+", encoding="utf-8") as handle:
        handle.write("content")
        handle.flush()
        with filelock.exclusive_file_lock(handle.fileno()):
            pass

    modes = [mode for mode, _, _ in fake.calls]
    assert modes == [fake.LK_NBLCK] * 26 + [fake.LK_UNLCK]
    assert fake.LK_LOCK not in modes
    assert len(sleeps) == 25
    # Lock, retries and unlock all target the same fixed byte, whatever the position.
    assert {offset for _, offset, _ in fake.calls} == {filelock._WIN_LOCK_OFFSET}


def test_windows_blocking_lock_times_out_only_with_explicit_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeMsvcrt(busy_attempts=10**6)
    _patch_windows(monkeypatch, fake)
    clock = iter(float(tick) for tick in range(10**6))
    monkeypatch.setattr("cyt.platform.filelock.time.monotonic", lambda: next(clock))
    path = tmp_path / "debug.lock"
    with path.open("a+", encoding="utf-8") as handle:
        with pytest.raises(TimeoutError):
            filelock.acquire_exclusive_file_lock(handle.fileno(), timeout=3.0)
    assert fake.LK_UNLCK not in [mode for mode, _, _ in fake.calls]


def test_windows_lock_propagates_unexpected_errors_but_try_lock_reports_false(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeMsvcrt(busy_attempts=2, busy_errno=errno.EBADF)
    _patch_windows(monkeypatch, fake)
    path = tmp_path / "debug.lock"
    with path.open("a+", encoding="utf-8") as handle:
        with pytest.raises(OSError, match="lock violation"):
            filelock.acquire_exclusive_file_lock(handle.fileno())
        assert filelock.try_exclusive_file_lock(handle.fileno()) is False


def test_posix_lock_uses_flock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    busy = [2]

    def flock(fd: int, operation: int) -> None:
        calls.append(operation)
        if operation == 4 | 2 and busy[0] > 0:
            busy[0] -= 1
            raise BlockingIOError(errno.EWOULDBLOCK, "busy")

    fake_fcntl = SimpleNamespace(LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, flock=flock)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(filelock, "_fcntl", lambda: fake_fcntl)
    monkeypatch.setattr("cyt.platform.filelock.time.sleep", lambda _seconds: None)

    with filelock.exclusive_file_lock(7):
        pass
    assert calls == [2, 8]  # plain blocking flock, then unlock

    calls.clear()
    assert filelock.try_exclusive_file_lock(7) is False
    with filelock.exclusive_file_lock(7, timeout=5.0):
        pass
    assert calls == [6, 6, 6, 8]


def test_posix_lock_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def flock(fd: int, operation: int) -> None:
        raise BlockingIOError(errno.EWOULDBLOCK, "busy")

    fake_fcntl = SimpleNamespace(LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, flock=flock)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(filelock, "_fcntl", lambda: fake_fcntl)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        filelock.acquire_exclusive_file_lock(7, timeout=0.15)
    assert time.monotonic() - started < 5.0
