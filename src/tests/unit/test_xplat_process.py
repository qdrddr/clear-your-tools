"""Cross-platform behaviour of ``cyt.platform.process`` (liveness probe, listener discovery)."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from cyt.platform import process as platform_process

_SLEEPER = [sys.executable, "-c", "import time; time.sleep(60)"]


class _FakeFunc:
    """Stand-in for a ctypes foreign function (accepts ``argtypes``/``restype``)."""

    def __init__(self, result: object) -> None:
        self.result = result
        self.calls: list[tuple[object, ...]] = []

    def __call__(self, *args: object) -> object:
        self.calls.append(args)
        return self.result


class _FakeKernel32:
    def __init__(self, *, handle: int | None, waited: int, exit_code_ok: int = 1) -> None:
        self.OpenProcess = _FakeFunc(handle)
        self.WaitForSingleObject = _FakeFunc(waited)
        self.GetExitCodeProcess = _FakeFunc(exit_code_ok)
        self.CloseHandle = _FakeFunc(1)


def _patch_windows_api(
    monkeypatch: pytest.MonkeyPatch,
    kernel32: _FakeKernel32,
    *,
    last_error: int = 0,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        platform_process,
        "_windows_kernel32",
        lambda: (kernel32, lambda: last_error),
    )

    def forbidden_kill(pid: int, sig: int) -> None:
        raise AssertionError(f"os.kill({pid}, {sig}) must not run on Windows")

    monkeypatch.setattr("cyt.platform.process.os.kill", forbidden_kill)


def test_pid_alive_windows_running_process_never_calls_os_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kernel32 = _FakeKernel32(handle=0x1234, waited=platform_process._WAIT_TIMEOUT)
    _patch_windows_api(monkeypatch, kernel32)

    assert platform_process.pid_alive(4321) is True
    assert kernel32.OpenProcess.calls[0][2] == 4321
    assert kernel32.CloseHandle.calls == [(0x1234,)]


def test_pid_alive_windows_exited_process_with_open_handle_is_dead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kernel32 = _FakeKernel32(handle=0x1234, waited=platform_process._WAIT_OBJECT_0)
    _patch_windows_api(monkeypatch, kernel32)

    assert platform_process.pid_alive(4321) is False
    assert kernel32.CloseHandle.calls == [(0x1234,)]


@pytest.mark.parametrize(
    ("last_error", "expected"),
    [
        (platform_process._ERROR_ACCESS_DENIED, True),
        (87, False),  # ERROR_INVALID_PARAMETER: no such process
    ],
)
def test_pid_alive_windows_open_failure_uses_last_error(
    monkeypatch: pytest.MonkeyPatch,
    last_error: int,
    expected: bool,
) -> None:
    kernel32 = _FakeKernel32(handle=None, waited=0)
    _patch_windows_api(monkeypatch, kernel32, last_error=last_error)

    assert platform_process.pid_alive(4321) is expected
    assert kernel32.CloseHandle.calls == []


def test_pid_alive_windows_without_win32_api_is_dead(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(platform_process, "_windows_kernel32", lambda: None)
    assert platform_process.pid_alive(4321) is False


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_pid_alive_rejects_non_positive_pids(
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
) -> None:
    monkeypatch.setattr(sys, "platform", platform)

    def forbidden_kill(pid: int, sig: int) -> None:
        raise AssertionError("pid <= 0 would signal a whole process group")

    monkeypatch.setattr("cyt.platform.process.os.kill", forbidden_kill)
    assert platform_process.pid_alive(0) is False
    assert platform_process.pid_alive(-1) is False


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (None, True),
        (PermissionError(1, "not permitted"), True),
        (ProcessLookupError(3, "no such process"), False),
        (OSError(22, "invalid"), False),
    ],
)
def test_pid_alive_posix_uses_signal_zero(
    monkeypatch: pytest.MonkeyPatch,
    error: OSError | None,
    expected: bool,
) -> None:
    calls: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        calls.append((pid, sig))
        if error is not None:
            raise error

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("cyt.platform.process.os.kill", fake_kill)

    assert platform_process.pid_alive(4321) is expected
    assert calls == [(4321, 0)]


def _spawn_sleeper() -> subprocess.Popen[bytes]:
    creationflags = 0  # Popen's default
    if sys.platform == "win32":
        # Same flags as the hook daemon: no shared console with the caller.
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    return subprocess.Popen(
        _SLEEPER,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
    )


def test_pid_alive_real_process_alive_then_dead() -> None:
    """Real probe on the host OS: alive while running, dead once it exited."""
    child = _spawn_sleeper()
    try:
        assert platform_process.pid_alive(child.pid) is True
        # The probe must be side-effect free: the child keeps running after it.
        assert platform_process.pid_alive(child.pid) is True
        assert child.poll() is None
    finally:
        child.kill()
        child.wait(timeout=10)
    assert platform_process.pid_alive(child.pid) is False
    assert platform_process.pid_alive(os.getpid()) is True


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process handles")
def test_pid_alive_windows_exited_child_with_unreaped_handle_is_dead() -> None:
    child = _spawn_sleeper()
    try:
        child.kill()
        deadline = time.monotonic() + 10
        # ``child`` still holds a process handle, so the PID cannot be reused yet.
        while platform_process.pid_alive(child.pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert platform_process.pid_alive(child.pid) is False
    finally:
        child.wait(timeout=10)


@pytest.mark.skipif(sys.platform != "win32", reason="taskkill")
def test_terminate_process_windows_kills_windowless_child() -> None:
    child = _spawn_sleeper()
    try:
        platform_process.terminate_process(child.pid, grace_seconds=0.5)
        child.wait(timeout=10)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)
    assert platform_process.pid_alive(child.pid) is False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_terminate_process_posix_kills_child() -> None:
    child = _spawn_sleeper()
    try:
        platform_process.terminate_process(child.pid, grace_seconds=2.0)
        child.wait(timeout=10)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)
    assert platform_process.pid_alive(child.pid) is False


def _netstat_result(stdout: str) -> SimpleNamespace:
    return SimpleNamespace(returncode=0, stdout=stdout)


_GERMAN_NETSTAT = (
    "\n"
    "Aktive Verbindungen\n"
    "\n"
    "  Proto  Lokale Adresse         Remoteadresse          Status           PID\n"
    "  TCP    0.0.0.0:135            0.0.0.0:0              ABHÖREN         1100\n"
    "  TCP    127.0.0.1:8834         0.0.0.0:0              ABHÖREN         54321\n"
    "  TCP    127.0.0.1:50111        127.0.0.1:8834         HERGESTELLT     777\n"
    "  TCP    127.0.0.1:8834         127.0.0.1:50111        HERGESTELLT     54321\n"
)


@pytest.mark.parametrize(
    "state",
    ["LISTENING", "ABHÖREN", "ÉCOUTE", "ESCUCHANDO", "EN ÉCOUTE"],
)
def test_find_listen_pids_windows_ignores_localized_state(state: str) -> None:
    netstat_output = f"  TCP    127.0.0.1:8834         0.0.0.0:0              {state}       54321\n"
    with (
        patch.object(sys, "platform", "win32"),
        patch.object(
            platform_process.subprocess,
            "run",
            return_value=_netstat_result(netstat_output),
        ),
    ):
        assert platform_process.find_listen_pids(8834) == [54321]


def test_find_listen_pids_windows_german_sample_skips_connections() -> None:
    with (
        patch.object(sys, "platform", "win32"),
        patch.object(
            platform_process.subprocess,
            "run",
            return_value=_netstat_result(_GERMAN_NETSTAT),
        ) as run,
    ):
        assert platform_process.find_listen_pids(8834) == [54321]
        assert platform_process.find_listen_pids(50111) == []
    # Undecodable OEM bytes in a localized state name must not raise.
    assert run.call_args.kwargs["errors"] == "replace"


@pytest.mark.parametrize(
    ("host", "addr", "expected"),
    [
        ("127.0.0.1", "127.0.0.1:8834", True),
        ("127.0.0.1", "0.0.0.0:8834", True),
        ("127.0.0.1", "127.0.0.10:8834", False),
        ("127.0.0.1", "127.0.0.1:18834", False),
        ("127.0.0.1", "192.168.1.20:8834", False),
        ("127.0.0.1", "[::]:8834", False),
        ("127.0.0.1", "[::1]:8834", False),
        ("::1", "[::1]:8834", True),
        ("::1", "[::]:8834", True),
        ("::1", "0.0.0.0:8834", False),
        ("localhost", "[::1]:8834", True),
        ("localhost", "127.0.0.1:8834", True),
        ("0.0.0.0", "192.168.1.20:8834", True),
        ("*", "[::]:8834", True),
        ("0.0.0.0", "192.168.1.20:8835", False),
    ],
)
def test_windows_listen_addr_matches_exact_host(host: str, addr: str, expected: bool) -> None:
    assert platform_process._windows_listen_addr_matches(host, addr, ":8834") is expected


def test_find_listen_pids_windows_does_not_match_other_loopback_address() -> None:
    netstat_output = (
        "  TCP    127.0.0.10:8834        0.0.0.0:0              LISTENING       999\n"
        "  TCP    127.0.0.1:8834         0.0.0.0:0              LISTENING       54321\n"
    )
    with (
        patch.object(sys, "platform", "win32"),
        patch.object(
            platform_process.subprocess,
            "run",
            return_value=_netstat_result(netstat_output),
        ),
    ):
        assert platform_process.find_listen_pids(8834) == [54321]


@pytest.mark.skipif(sys.platform != "win32", reason="real netstat")
def test_find_listen_pids_windows_finds_real_listener() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        assert platform_process.find_listen_pids(port) == [os.getpid()]
    assert platform_process.find_listen_pids(port) == []
