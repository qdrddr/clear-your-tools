"""Who owns the process listening on a loopback port? (stdlib only; no cyt imports)

``/health`` is easy to imitate: on a shared machine another user can bind the hook daemon port
first and answer ``{"name": "cyt", "hook": true}``. Before hook payloads (prompts, tool
arguments) are sent to a listener, check that it runs as the current OS user.

The answer is three-valued: ``True`` (ours), ``False`` (somebody else's) and ``None`` when the
platform gives no answer (tool missing, process gone); callers treat ``None`` as "no objection"
so ordinary single-user setups keep working. ``cyt.proxy.listener_owner`` builds on the same
helpers for ``cyt launch``.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from cyt_client.compat import is_windows

__all__ = [
    "OWNER_CHECK_ENV",
    "listener_owned_by_current_user",
    "listener_owned_by_current_user_cached",
]

# Set to 0 to skip the check, e.g. when the server runs in a container that publishes the port.
OWNER_CHECK_ENV = "CYT_PROXY_OWNER_CHECK"
_OFF_VALUES = frozenset({"0", "false", "no", "off"})
_CACHE_TTL_SECONDS = 30.0

_LOCAL_HOST = "127.0.0.1"
_PROC_NET_TCP_FILES = (Path("/proc/net/tcp"), Path("/proc/net/tcp6"))
_TCP_LISTEN_STATE = "0A"
# /proc/net/tcp prints IPv4 addresses as little-endian hex.
_IPV4_LOCAL_BINDS = frozenset({"0100007F", "00000000"})
_UID_FIELD = 7
# ``netstat`` prints this remote address for listening sockets in every display language.
_NETSTAT_LISTEN_REMOTE_ADDRS = frozenset({"0.0.0.0:0", "[::]:0", "*:*"})
_NETSTAT_LOOPBACK_BINDS = frozenset({"127.0.0.1", "0.0.0.0"})

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TOKEN_QUERY = 0x0008
_TOKEN_USER_CLASS = 1
_ERROR_ACCESS_DENIED = 5

_cache: dict[int, tuple[bool | None, float]] = {}


def owner_check_disabled() -> bool:
    return os.environ.get(OWNER_CHECK_ENV, "").strip().lower() in _OFF_VALUES


def listener_owned_by_current_user(port: int) -> bool | None:
    """Whether the listener on ``127.0.0.1:port`` runs as the current OS user."""
    if owner_check_disabled():
        return None
    if is_windows():
        return _windows_listener_owned(port)
    return _posix_listener_owned(port)


def listener_owned_by_current_user_cached(port: int) -> bool | None:
    """:func:`listener_owned_by_current_user`, remembered for a few seconds per port.

    The lookup spawns ``netstat`` (Windows) or ``lsof`` (macOS); hook clients probe the same
    port repeatedly.
    """
    now = time.monotonic()
    cached = _cache.get(port)
    if cached is not None and now - cached[1] < _CACHE_TTL_SECONDS:
        return cached[0]
    verdict = listener_owned_by_current_user(port)
    _cache[port] = (verdict, now)
    return verdict


def clear_owner_cache() -> None:
    _cache.clear()


def _current_uid() -> int | None:
    getuid: Callable[[], int] | None = getattr(os, "getuid", None)
    return getuid() if getuid is not None else None


def _accepts_connections(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.0)
        return sock.connect_ex((_LOCAL_HOST, port)) == 0


# --- POSIX -----------------------------------------------------------------------------------


def _proc_listener_uids(port: int) -> set[int] | None:
    """UIDs of sockets listening on *port* per ``/proc/net/tcp*`` (Linux); None if unreadable."""
    port_hex = f"{port:04X}"
    uids: set[int] = set()
    readable = False
    for path in _PROC_NET_TCP_FILES:
        try:
            lines = path.read_text(encoding="ascii", errors="replace").splitlines()[1:]
        except OSError:
            continue
        readable = True
        for line in lines:
            fields = line.split()
            if len(fields) <= _UID_FIELD or fields[3] != _TCP_LISTEN_STATE:
                continue
            address, _, local_port = fields[1].rpartition(":")
            if local_port.upper() != port_hex:
                continue
            if len(address) == 8 and address.upper() not in _IPV4_LOCAL_BINDS:
                continue
            if fields[_UID_FIELD].isdigit():
                uids.add(int(fields[_UID_FIELD]))
    return uids if readable else None


def _lsof_listen_pids(port: int) -> list[int]:
    """PIDs with a TCP socket in LISTEN state on *port*, as far as ``lsof`` lets us see.

    Only the LISTEN form is used: a looser ``lsof -i :port`` also lists our own processes that
    are merely *connected* to the port (an agent talking to a foreign listener), which would
    make that listener look like ours.
    """
    try:
        result = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return []
    pids = [int(line) for line in result.stdout.split() if line.strip().isdigit()]
    return list(dict.fromkeys(pids))


def _ps_process_uid(pid: int) -> int | None:
    try:
        result = subprocess.run(
            ["ps", "-o", "uid=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    value = result.stdout.strip()
    return int(value) if result.returncode == 0 and value.isdigit() else None


def _posix_listener_owned(port: int) -> bool | None:
    uid = _current_uid()
    if uid is None:
        return None
    proc_uids = _proc_listener_uids(port)
    if proc_uids:
        return proc_uids == {uid}
    if proc_uids is not None:
        return None  # Linux, and nothing listens there.
    # macOS / BSD: an unprivileged lsof lists only the caller's own sockets.
    if shutil.which("lsof") is None:
        return None
    pids = _lsof_listen_pids(port)
    if not pids:
        # Something answers on the port but it is not visible to us: another user's process.
        return False if _accepts_connections(port) else None
    owners = {_ps_process_uid(pid) for pid in pids}
    if owners == {uid}:
        return True
    return None if None in owners and owners <= {uid, None} else False


# --- Windows ---------------------------------------------------------------------------------


def _netstat_loopback_listen_pid(line: str, port_token: str) -> int | None:
    """PID of a ``netstat -ano`` row listening on 127.0.0.1 or 0.0.0.0 at *port_token*."""
    parts = line.split()
    if len(parts) < 5 or parts[0].upper() != "TCP" or parts[2] not in _NETSTAT_LISTEN_REMOTE_ADDRS:
        return None
    host, sep, port = parts[1].rpartition(":")
    if not sep or f":{port}" != port_token or host not in _NETSTAT_LOOPBACK_BINDS:
        return None
    return int(parts[-1]) if parts[-1].isdigit() else None


def _windows_listen_pids(port: int) -> list[int]:
    try:
        result = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )
    except OSError:
        return []
    if result.returncode != 0:
        return []
    port_token = f":{port}"
    pids = [_netstat_loopback_listen_pid(line, port_token) for line in result.stdout.splitlines()]
    return list(dict.fromkeys(pid for pid in pids if pid is not None))


def _windows_process_user_sid(pid: int | None) -> str | None:
    """String SID of the user running *pid* (``None`` = this process).

    Raises ``PermissionError`` when the process exists but may not be opened, which is what
    happens for a process that belongs to another user. ``None`` when the answer is unknown.
    """
    import ctypes
    from ctypes import wintypes

    win_dll: Callable[..., ctypes.CDLL] | None = getattr(ctypes, "WinDLL", None)
    get_last_error: Callable[[], int] | None = getattr(ctypes, "get_last_error", None)
    if win_dll is None or get_last_error is None:
        return None
    kernel32 = win_dll("kernel32", use_last_error=True)
    advapi32 = win_dll("advapi32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]

    def fail() -> None:
        if get_last_error() == _ERROR_ACCESS_DENIED:
            raise PermissionError(_ERROR_ACCESS_DENIED, "process belongs to another user")

    if pid is None:
        process = kernel32.GetCurrentProcess()
    else:
        process = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not process:
            fail()
            return None
    token = wintypes.HANDLE()
    try:
        if not advapi32.OpenProcessToken(process, _TOKEN_QUERY, ctypes.byref(token)):
            # Opening the process worked, so its DACL lets us in (another user's process
            # already fails above); a denied token is typically our own elevated process.
            return None
    finally:
        if pid is not None:
            kernel32.CloseHandle(process)
    try:
        size = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, _TOKEN_USER_CLASS, None, 0, ctypes.byref(size))
        buffer = ctypes.create_string_buffer(size.value)
        if not size.value or not advapi32.GetTokenInformation(
            token,
            _TOKEN_USER_CLASS,
            buffer,
            size,
            ctypes.byref(size),
        ):
            return None
        # TOKEN_USER starts with SID_AND_ATTRIBUTES, whose first member is the PSID.
        sid_pointer = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p)).contents
        sid_text = wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(sid_pointer, ctypes.byref(sid_text)):
            return None
        try:
            return sid_text.value
        finally:
            kernel32.LocalFree(sid_text)
    finally:
        kernel32.CloseHandle(token)


def _windows_pid_owned(pid: int, current_sid: str) -> bool | None:
    try:
        sid = _windows_process_user_sid(pid)
    except PermissionError:
        return False
    return None if sid is None else sid == current_sid


def _windows_listener_owned(port: int) -> bool | None:
    pids = _windows_listen_pids(port)
    if not pids:
        return None
    try:
        current_sid = _windows_process_user_sid(None)
    except PermissionError:
        return None
    if current_sid is None:
        return None
    verdicts = {_windows_pid_owned(pid, current_sid) for pid in pids}
    if False in verdicts:
        return False
    return True if verdicts == {True} else None
